"""SQLite storage. Holds no raw email bodies; SMS are stored only after prefilter + redaction."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS accounts (
    email TEXT PRIMARY KEY,
    token_enc BLOB NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok',        -- ok | needs_reconnect
    added_at INTEGER NOT NULL,
    last_error TEXT,
    reconnect_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sms (
    id TEXT PRIMARY KEY,
    ts INTEGER NOT NULL,
    sender TEXT NOT NULL,
    body TEXT NOT NULL                         -- redacted
);
CREATE INDEX IF NOT EXISTS sms_ts ON sms(ts);
CREATE TABLE IF NOT EXISTS extractions (
    key TEXT PRIMARY KEY,                      -- source:account:msg_id
    source TEXT NOT NULL,
    account TEXT NOT NULL,
    msg_ts INTEGER NOT NULL,
    status TEXT NOT NULL,                      -- ok | failed | skipped
    data TEXT,                                 -- JSON of ExtractedEvent (ok only)
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS extractions_ts ON extractions(msg_ts);
CREATE TABLE IF NOT EXISTS decisions (
    merchant_key TEXT PRIMARY KEY,
    merchant TEXT NOT NULL,
    decision TEXT NOT NULL,                    -- keep | will_cancel | cancelled | not_sub
    decided_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    window TEXT NOT NULL,
    stats TEXT
);
"""


def _now() -> int:
    return int(time.time())


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if new:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA secure_delete=ON")
            self.conn.executescript(SCHEMA)

    def x(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, tuple(params))

    def tx(self):
        db = self

        class _Tx:
            def __enter__(self):
                db._lock.acquire()
                db.conn.execute("BEGIN")
                return db

            def __exit__(self, et, ev, tb):
                try:
                    db.conn.execute("ROLLBACK" if et else "COMMIT")
                finally:
                    db._lock.release()
                return False

        return _Tx()

    # ---- meta
    def get_meta(self, k: str) -> str | None:
        r = self.x("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r["v"] if r else None

    def set_meta(self, k: str, v: str) -> None:
        self.x("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    # ---- accounts
    def upsert_account(self, email: str, token_enc: bytes) -> None:
        self.x(
            """INSERT INTO accounts(email, token_enc, status, added_at) VALUES(?,?, 'ok', ?)
               ON CONFLICT(email) DO UPDATE SET token_enc=excluded.token_enc, status='ok', last_error=NULL,
               reconnect_count=accounts.reconnect_count+1""",
            (email.lower(), token_enc, _now()),
        )

    def list_accounts(self) -> list[sqlite3.Row]:
        return self.x("SELECT * FROM accounts ORDER BY email").fetchall()

    def set_account_status(self, email: str, status: str, error: str | None = None) -> None:
        self.x("UPDATE accounts SET status=?, last_error=? WHERE email=?", (status, error, email.lower()))

    def update_account_token(self, email: str, token_enc: bytes) -> None:
        self.x("UPDATE accounts SET token_enc=? WHERE email=?", (token_enc, email.lower()))

    def delete_account(self, email: str) -> bool:
        return self.x("DELETE FROM accounts WHERE email=?", (email.lower(),)).rowcount > 0

    # ---- sms
    def insert_sms(self, rows: list[tuple[str, int, str, str]]) -> int:
        with self.tx():
            before = self.conn.total_changes
            self.conn.executemany("INSERT OR IGNORE INTO sms(id, ts, sender, body) VALUES(?,?,?,?)", rows)
            return self.conn.total_changes - before

    def sms_since(self, ts: int) -> list[sqlite3.Row]:
        return self.x("SELECT * FROM sms WHERE ts>=? ORDER BY ts", (ts,)).fetchall()

    def sms_stats(self) -> tuple[int, int | None, int | None]:
        r = self.x("SELECT COUNT(*) c, MIN(ts) a, MAX(ts) b FROM sms").fetchone()
        return r["c"], r["a"], r["b"]

    # ---- extractions
    def known_keys(self, keys: list[str]) -> set[str]:
        out: set[str] = set()
        for i in range(0, len(keys), 500):
            chunk = keys[i : i + 500]
            q = "SELECT key FROM extractions WHERE status IN ('ok','skipped') AND key IN (%s)" % ",".join("?" * len(chunk))
            out.update(r["key"] for r in self.x(q, chunk))
        return out

    def save_extraction(self, key: str, source: str, account: str, msg_ts: int, status: str, data: dict | None) -> None:
        self.x(
            """INSERT INTO extractions(key, source, account, msg_ts, status, data, created_at) VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET status=excluded.status, data=excluded.data, created_at=excluded.created_at""",
            (key, source, account, msg_ts, status, json.dumps(data) if data is not None else None, _now()),
        )

    def extractions_since(self, ts: int) -> list[sqlite3.Row]:
        return self.x("SELECT * FROM extractions WHERE status='ok' AND msg_ts>=? ORDER BY msg_ts", (ts,)).fetchall()

    # ---- decisions
    def set_decision(self, merchant_key: str, merchant: str, decision: str) -> None:
        self.x(
            """INSERT INTO decisions(merchant_key, merchant, decision, decided_at) VALUES(?,?,?,?)
               ON CONFLICT(merchant_key) DO UPDATE SET decision=excluded.decision, merchant=excluded.merchant,
               decided_at=excluded.decided_at""",
            (merchant_key, merchant, decision, _now()),
        )

    def decisions(self) -> dict[str, sqlite3.Row]:
        return {r["merchant_key"]: r for r in self.x("SELECT * FROM decisions")}

    # ---- scans
    def start_scan(self, window: str) -> int:
        return self.x("INSERT INTO scans(started_at, window) VALUES(?,?)", (_now(), window)).lastrowid

    def finish_scan(self, scan_id: int, stats: dict) -> None:
        self.x("UPDATE scans SET finished_at=?, stats=? WHERE id=?", (_now(), json.dumps(stats), scan_id))

    def last_scan(self) -> sqlite3.Row | None:
        return self.x("SELECT * FROM scans WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()

    # ---- wipe
    def wipe_all(self) -> None:
        with self.tx():
            for t in ("accounts", "sms", "extractions", "decisions", "scans", "meta"):
                self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute("VACUUM")


def utc_ts(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())
