"""Scan orchestrator: collect -> prefilter -> redact -> extract (cached) -> analyze -> report."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from googleapiclient.errors import HttpError

from .analyze import analyze, build_events
from .crypto import SecretBox
from .db import DB, utc_ts
from .extract import BatchResult, Extractor, extract_all
from .models import RawMessage
from .prefilter import is_candidate
from .redact import redact
from .report import Report, build_report
from .sources.gmail import GmailAuthError, GmailReader, build_query

log = logging.getLogger(__name__)

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
_WINDOW = re.compile(r"^(\d{1,4})\s*(d|w|m|y)$", re.I)
MAX_DAYS = 3 * 366


class WindowError(ValueError):
    pass


def parse_window(s: str) -> tuple[str, timedelta]:
    m = _WINDOW.match((s or "").strip())
    if not m:
        raise WindowError("Use a window like 7d, 4w, 3m, 1y or 2y.")
    n, u = int(m.group(1)), m.group(2).lower()
    days = n * {"d": 1, "w": 7, "m": 31, "y": 366}[u]
    if days < 1 or days > MAX_DAYS:
        raise WindowError("Window must be between 1 day and 3 years.")
    return f"{n}{u}", timedelta(days=days)


@dataclass
class ScanStats:
    gmail_accounts: int = 0
    gmail_listed: int = 0
    gmail_cached: int = 0
    gmail_fetched: int = 0
    gmail_fetch_errors: int = 0
    sms_in_window: int = 0
    candidates: int = 0
    extracted_ok: int = 0
    extract_failed: int = 0
    claude_requests: int = 0
    est_cost_usd: float = 0.0
    seconds: float = 0.0


@dataclass
class ScanResult:
    report: Report
    stats: ScanStats
    warnings: list[str] = field(default_factory=list)
    cancelled: bool = False


class Scanner:
    def __init__(self, db: DB, box: SecretBox, extractor: Extractor | None, gmail_categories: list[str],
                 batch_size: int = 15, reader_factory=GmailReader, model: str = ""):
        self.db, self.box, self.extractor = db, box, extractor
        self.categories, self.batch_size = gmail_categories, batch_size
        self.reader_factory = reader_factory
        self.model = model
        self._lock = threading.Lock()
        self.cancel = threading.Event()

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def run(self, window: str, progress: Callable[[str], None] = lambda s: None) -> ScanResult:
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("A scan is already running.")
        self.cancel.clear()
        try:
            return self._run(window, progress)
        finally:
            self._lock.release()

    # ------------------------------------------------------------------
    def _run(self, window: str, progress: Callable[[str], None]) -> ScanResult:
        t0 = time.time()
        label, delta = parse_window(window)
        now = datetime.now(timezone.utc)
        since = now - delta
        since_ts = utc_ts(since)
        st = ScanStats()
        warnings: list[str] = []
        scan_id = self.db.start_scan(label)
        candidates: list[RawMessage] = []

        # ---------------- Gmail
        accounts = self.db.list_accounts()
        st.gmail_accounts = len(accounts)
        if not accounts:
            warnings.append("No Gmail account connected yet. Use /connect.")
        query = build_query(since_ts, self.categories)
        for acc in accounts:
            if self.cancel.is_set():
                break
            email = acc["email"]
            if acc["status"] == "needs_reconnect":
                warnings.append(f"{email}: access expired or was revoked. Send /connect to reconnect it.")
                continue
            try:
                token_json = self.box.decrypt(acc["token_enc"])
            except ValueError as e:
                warnings.append(f"{email}: {e}")
                continue
            reader = self.reader_factory(
                email, token_json, on_token_refresh=lambda j, e=email: self.db.update_account_token(e, self.box.encrypt(j))
            )
            try:
                progress(f"📬 {email}: searching…")
                ids = reader.list_ids(query, self.cancel)
                st.gmail_listed += len(ids)
                keys = {f"gmail:{email}:{i}": i for i in ids}
                known = self.db.known_keys(list(keys))
                todo = [i for k, i in keys.items() if k not in known]
                st.gmail_cached += len(ids) - len(todo)
                progress(f"📬 {email}: {len(ids)} matching emails, {len(todo)} new to read…")
                last = [time.time()]

                def tick(n, email=email, total=len(todo)):
                    if time.time() - last[0] > 8:
                        last[0] = time.time()
                        progress(f"📬 {email}: read {n}/{total}…")

                for item in reader.fetch(todo, self.cancel, tick):
                    if isinstance(item, Exception):
                        st.gmail_fetch_errors += 1
                        continue
                    st.gmail_fetched += 1
                    if is_candidate(item.subject, item.body):
                        item.subject, item.body = redact(item.subject), redact(item.body)
                        item.sender = redact(item.sender)
                        candidates.append(item)
                    else:
                        self.db.save_extraction(item.key, "gmail", email, utc_ts(item.date), "skipped", None)
            except GmailAuthError:
                self.db.set_account_status(email, "needs_reconnect", "token refresh failed")
                warnings.append(f"{email}: access expired or was revoked. Send /connect to reconnect it.")
            except HttpError as e:
                warnings.append(f"{email}: Gmail error {e.resp.status}; partial results.")
            except Exception as e:  # noqa: BLE001
                log.exception("gmail failure")
                warnings.append(f"{email}: unexpected error ({type(e).__name__}); partial results.")

        # ---------------- SMS
        count, _, newest = self.db.sms_stats()
        if count == 0:
            warnings.append("No SMS imported yet. Send me your SMS Backup & Restore file (/sms explains how).")
        else:
            if newest and newest < utc_ts(now - timedelta(days=3)):
                warnings.append(f"Newest imported SMS is from {datetime.fromtimestamp(newest, tz=timezone.utc):%d %b %Y}. "
                                "Send a fresh backup to cover the days since.")
            sms_rows = self.db.sms_since(since_ts)
            st.sms_in_window = len(sms_rows)
            sms_msgs = [RawMessage("sms", "sms", r["id"], datetime.fromtimestamp(r["ts"], tz=timezone.utc),
                                   r["sender"], "", r["body"]) for r in sms_rows]
            known = self.db.known_keys([m.key for m in sms_msgs])
            candidates += [m for m in sms_msgs if m.key not in known]

        # ---------------- Extract
        st.candidates = len(candidates)
        if candidates and not self.cancel.is_set():
            if self.extractor is None:
                warnings.append("Claude API key not configured; new messages were not analysed.")
            else:
                progress(f"🧠 Reading {len(candidates)} money-related messages with Claude…")
                done = [0]
                last = [time.time()]

                def save(results: list[BatchResult]):
                    for r in results:
                        if r.events is None:
                            st.extract_failed += 1
                            self.db.save_extraction(r.msg.key, r.msg.source, r.msg.account, utc_ts(r.msg.date), "failed", None)
                        else:
                            st.extracted_ok += 1
                            self.db.save_extraction(
                                r.msg.key, r.msg.source, r.msg.account, utc_ts(r.msg.date), "ok",
                                {"events": [e.model_dump(mode="json") for e in r.events]},
                            )
                    done[0] += len(results)
                    if time.time() - last[0] > 8:
                        last[0] = time.time()
                        progress(f"🧠 Analysed {done[0]}/{len(candidates)}…")

                extract_all(self.extractor, candidates, self.batch_size, cancel=self.cancel, on_done=save)
                usage = getattr(self.extractor, "usage", None)
                if usage:
                    st.claude_requests = usage["requests"]
                    pin, pout = PRICES.get(self.model, (0, 0))
                    st.est_cost_usd = round(usage["input_tokens"] / 1e6 * pin + usage["output_tokens"] / 1e6 * pout, 3)
                    usage.update({"input_tokens": 0, "output_tokens": 0, "requests": 0})
        if st.extract_failed:
            warnings.append(f"{st.extract_failed} messages couldn't be analysed; they'll be retried next scan.")
        if st.gmail_fetch_errors:
            warnings.append(f"{st.gmail_fetch_errors} emails couldn't be downloaded; they'll be retried next scan.")
        if delta.days < 60:
            warnings.append("Short window: yearly or quarterly plans only show up if they renewed inside it. Try /scan 1y.")

        cancelled = self.cancel.is_set()
        st.seconds = round(time.time() - t0, 1)
        self.db.finish_scan(scan_id, st.__dict__)
        self.db.set_meta("last_window", label)
        self.db.set_meta("last_warnings", json.dumps(warnings))
        report = self.current_report(label, warnings, stats=st, cancelled=cancelled)
        return ScanResult(report, st, warnings, cancelled)

    # ------------------------------------------------------------------
    def current_report(self, label: str, warnings: list[str], stats: ScanStats | None = None,
                       cancelled: bool = False, show_all: bool = False) -> Report:
        _, delta = parse_window(label)
        since_ts = utc_ts(datetime.now(timezone.utc) - delta)
        rows = [{"key": r["key"], "source": r["source"], "account": r["account"], "msg_ts": r["msg_ts"],
                 "events": json.loads(r["data"])["events"]} for r in self.db.extractions_since(since_ts)]
        decisions = {k: dict(v) for k, v in self.db.decisions().items()}
        subs = analyze(build_events(rows), date.today(), decisions)
        header = f"🔎 <b>KillSubs report</b>, last {label}"
        if cancelled:
            header += " (scan stopped early: partial results)"
        if stats:
            src = f"{stats.gmail_accounts} Gmail account(s), {stats.sms_in_window} SMS"
            header += f"\n<i>{src} · {stats.candidates} new messages analysed · {stats.seconds}s"
            if stats.est_cost_usd:
                header += f" · ≈${stats.est_cost_usd} Claude"
            header += "</i>"
        rep = build_report(subs, decisions, header, warnings, show_all=show_all)
        try:
            id_map = json.loads(self.db.get_meta("id_map") or "{}")
        except ValueError:
            id_map = {}
        id_map.update(rep.id_map)
        self.db.set_meta("id_map", json.dumps(id_map))
        return rep
