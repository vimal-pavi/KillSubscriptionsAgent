"""Import Android SMS from an 'SMS Backup & Restore' export (XML, optionally .zip/.gz).

Security:
  * defusedxml blocks DTDs / entity expansion / external entities (XXE, billion laughs)
  * streaming parse with element clearing -> bounded memory
  * decompressed size cap -> no zip bombs
  * only prefiltered, redacted financial SMS are stored; personal chats are discarded
"""
from __future__ import annotations

import gzip
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Iterator

from defusedxml.ElementTree import iterparse

from ..prefilter import is_candidate
from ..redact import redact

MAX_DECOMPRESSED = 600 * 1024 * 1024  # 600 MB
_PERSONAL_NUMBER = re.compile(r"^\+?\d[\d\s-]{9,}$")


class SmsImportError(Exception):
    pass


@dataclass
class ImportStats:
    total: int = 0
    inbox: int = 0
    kept: int = 0
    new: int = 0
    oldest_ms: int | None = None
    newest_ms: int | None = None


class _CappedReader(io.RawIOBase):
    def __init__(self, f: IO[bytes], cap: int):
        self.f, self.cap, self.n = f, cap, 0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:
        data = self.f.read(len(b))
        self.n += len(data)
        if self.n > self.cap:
            raise SmsImportError("Backup is larger than the 600 MB safety limit.")
        b[: len(data)] = data
        return len(data)


def _open_xml(path: Path) -> IO[bytes]:
    with open(path, "rb") as fh:
        magic = fh.read(4)
    if magic.startswith(b"PK"):
        zf = zipfile.ZipFile(path)
        names = [n for n in zf.namelist() if n.lower().endswith(".xml") and not n.startswith("__MACOSX")]
        if not names:
            raise SmsImportError("The zip file has no .xml inside.")
        inner = zf.open(max(names, key=lambda n: zf.getinfo(n).file_size))
        return io.BufferedReader(_CappedReader(inner, MAX_DECOMPRESSED))
    if magic.startswith(b"\x1f\x8b"):
        return io.BufferedReader(_CappedReader(gzip.open(path, "rb"), MAX_DECOMPRESSED))
    return io.BufferedReader(_CappedReader(open(path, "rb"), MAX_DECOMPRESSED))


def iter_sms(path: Path) -> Iterator[dict]:
    """Yield attribute dicts of <sms> elements. Raises SmsImportError on bad files."""
    f = _open_xml(path)
    try:
        saw_root = False
        for event, el in iterparse(f, events=("start", "end"), forbid_dtd=True):
            if event == "start":
                if not saw_root:
                    if el.tag != "smses":
                        raise SmsImportError(
                            "This doesn't look like an SMS Backup & Restore file (root element is not <smses>)."
                        )
                    saw_root = True
                continue
            if el.tag == "sms":
                yield dict(el.attrib)
                el.clear()
            elif el.tag == "mms":
                el.clear()
    except SmsImportError:
        raise
    except Exception as e:  # noqa: BLE001 - ParseError, DTDForbidden, EntitiesForbidden...
        raise SmsImportError(f"Could not read the backup file: {type(e).__name__}") from e
    finally:
        f.close()


def parse_backup(path: Path) -> tuple[list[tuple[str, int, str, str]], ImportStats]:
    """Return rows (id, ts_seconds, sender, redacted_body) for financial SMS, plus stats."""
    st = ImportStats()
    rows: list[tuple[str, int, str, str]] = []
    for a in iter_sms(Path(path)):
        st.total += 1
        if a.get("type") not in ("1", None):  # 1 = received; skip sent/drafts
            continue
        st.inbox += 1
        sender = (a.get("address") or "").strip()
        body = a.get("body") or ""
        try:
            ms = int(a.get("date") or 0)
        except ValueError:
            continue
        if ms <= 0:
            continue
        st.oldest_ms = ms if st.oldest_ms is None else min(st.oldest_ms, ms)
        st.newest_ms = ms if st.newest_ms is None else max(st.newest_ms, ms)
        if _PERSONAL_NUMBER.match(sender):
            continue  # a person, not a bank/merchant shortcode
        if not is_candidate("", body):
            continue
        sid = hashlib.sha256(f"{sender}|{ms}|{body}".encode()).hexdigest()[:24]
        rows.append((sid, ms // 1000, sender[:40], redact(body)[:2000]))
        st.kept += 1
    if st.total == 0:
        raise SmsImportError("No SMS found in the file.")
    return rows, st
