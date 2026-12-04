"""Gmail source: read-only OAuth, search, fetch, MIME -> text.

OAuth "paste-back" flow (works from a phone, no open ports):
  1. bot sends an authorization URL (PKCE + random state, scope gmail.readonly only)
  2. you approve on Google's own page; Google redirects to http://localhost/?code=...
     which fails to load on your phone -- that's expected
  3. you copy that address and paste it to the bot; it checks `state`, exchanges the
     single-use code, deletes your message, and stores the refresh token encrypted.
"""
from __future__ import annotations

import base64
import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import parse_qs, urlparse

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from ..models import RawMessage

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
REDIRECT_URI = "http://localhost"
FLOW_TTL = 600
MAX_BODY = 6000
FETCH_THREADS = 6

QUERY_TERMS = (
    'subscription OR subscribed OR renewal OR renew OR renewed OR receipt OR invoice OR payment OR paid '
    'OR debited OR charged OR billed OR bill OR autopay OR "auto-pay" OR "auto renew" OR mandate OR trial '
    'OR membership OR transaction OR purchase OR refund OR "standing instruction" OR "your plan" OR order'
)
ALL_CATEGORIES = ["primary", "updates", "promotions", "social", "forums"]


class GmailAuthError(Exception):
    """Token expired/revoked: user must /connect again."""


class OAuthFlowError(Exception):
    pass


# ---------------------------------------------------------------- OAuth
class OAuthManager:
    def __init__(self, client_secret_file: Path):
        if not client_secret_file or not Path(client_secret_file).is_file():
            raise OAuthFlowError(
                "Google OAuth client file not found. Set GOOGLE_CLIENT_SECRET_FILE (see docs/SETUP.md)."
            )
        self._cfg = json.loads(Path(client_secret_file).read_text())
        if "installed" not in self._cfg:
            raise OAuthFlowError("The Google OAuth client must be of type 'Desktop app'.")
        self._pending: dict[str, tuple[Flow, float]] = {}
        self._lock = threading.Lock()

    def start(self, port: int | None = None) -> str:
        redirect = f"http://127.0.0.1:{port}" if port else REDIRECT_URI
        flow = Flow.from_client_config(self._cfg, scopes=SCOPES, redirect_uri=redirect)
        state = secrets.token_urlsafe(24)
        url, _ = flow.authorization_url(
            access_type="offline", prompt="consent select_account", include_granted_scopes="false", state=state
        )
        with self._lock:
            now = time.time()
            self._pending = {s: v for s, v in self._pending.items() if now - v[1] < FLOW_TTL}
            self._pending[state] = (flow, now)
        return url

    def has_pending(self) -> bool:
        now = time.time()
        return any(now - t < FLOW_TTL for _, t in self._pending.values())

    def finish(self, pasted: str) -> tuple[str, str]:
        """Returns (email, authorized_user_json)."""
        pasted = pasted.strip()
        try:
            q = parse_qs(urlparse(pasted).query)
        except ValueError as e:
            raise OAuthFlowError("That doesn't look like the localhost address.") from e
        if "error" in q:
            raise OAuthFlowError(f"Google returned an error: {q['error'][0]}")
        code, state = (q.get("code") or [None])[0], (q.get("state") or [None])[0]
        if not code or not state:
            raise OAuthFlowError("I couldn't find `code` and `state` in that address. Paste the whole URL.")
        with self._lock:
            entry = self._pending.pop(state, None)
        if not entry or time.time() - entry[1] > FLOW_TTL:
            raise OAuthFlowError("This link is unknown or expired. Run /connect again.")
        flow, _ = entry
        granted = set((q.get("scope") or [""])[0].split())
        if granted and not granted.issubset(set(SCOPES) | {"openid", "email", "profile"}):
            raise OAuthFlowError("Unexpected scopes were granted; refusing.")
        try:
            flow.fetch_token(code=code)
        except Exception as e:  # noqa: BLE001
            raise OAuthFlowError(f"Google rejected the code ({type(e).__name__}). Run /connect again.") from e
        creds = flow.credentials
        if not creds.refresh_token:
            raise OAuthFlowError("Google didn't return a refresh token. Remove the app at "
                                 "myaccount.google.com/permissions and /connect again.")
        svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        email = svc.users().getProfile(userId="me").execute()["emailAddress"].lower()
        return email, creds.to_json()


def revoke(authorized_user_json: str) -> bool:
    import requests

    info = json.loads(authorized_user_json)
    tok = info.get("refresh_token") or info.get("token")
    if not tok:
        return False
    try:
        r = requests.post("https://oauth2.googleapis.com/revoke", params={"token": tok}, timeout=15)
        return r.status_code == 200
    except requests.RequestException:
        return False


# ---------------------------------------------------------------- reading
def build_query(after_ts: int, categories: list[str]) -> str:
    excluded = [c for c in ALL_CATEGORIES if c not in categories and c != "primary"]
    parts = [f"after:{after_ts}", "-in:chats", "-in:spam", "-in:trash"]
    parts += [f"-category:{c}" for c in excluded]
    if categories == ["primary"]:
        parts.append("category:primary")
    parts.append(f"({QUERY_TERMS})")
    return " ".join(parts)


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table", "td"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "title"):
            self._skip += 1
        elif tag in self._BLOCK:
            self.out.append("\n" if tag != "td" else " ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "title") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtractor()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001
        pass
    text = "".join(p.out)
    lines = [" ".join(l.split()) for l in text.splitlines()]
    return "\n".join(l for l in lines if l)


def _b64(data: str) -> str:
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    return raw.decode("utf-8", errors="replace")


def payload_text(payload: dict) -> str:
    plain: list[str] = []
    html: list[str] = []

    def walk(p: dict):
        mt = (p.get("mimeType") or "").lower()
        data = (p.get("body") or {}).get("data")
        if data and mt == "text/plain":
            plain.append(_b64(data))
        elif data and mt == "text/html":
            html.append(_b64(data))
        for c in p.get("parts") or []:
            walk(c)

    walk(payload)
    if plain and sum(len(x.strip()) for x in plain) > 40:
        text = "\n".join(plain)
        text = "\n".join(" ".join(l.split()) for l in text.splitlines() if l.strip())
    else:
        text = "\n".join(html_to_text(h) for h in html)
    return text[:MAX_BODY]


def to_raw_message(account: str, msg: dict) -> RawMessage:
    headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
    name, addr = parseaddr(headers.get("from", ""))
    sender = f"{name} <{addr}>" if name else addr
    ts = int(msg.get("internalDate", "0")) / 1000
    return RawMessage(
        source="gmail",
        account=account,
        msg_id=msg["id"],
        date=datetime.fromtimestamp(ts, tz=timezone.utc),
        sender=sender[:200],
        subject=headers.get("subject", "")[:300],
        body=payload_text(msg.get("payload", {})),
    )


class GmailReader:
    def __init__(self, account: str, authorized_user_json: str, on_token_refresh: Callable[[str], None] | None = None):
        self.account = account
        self._creds = Credentials.from_authorized_user_info(json.loads(authorized_user_json), SCOPES)
        self._on_refresh = on_token_refresh
        self._local = threading.local()
        self._creds_lock = threading.Lock()

    def _ensure_creds(self) -> None:
        with self._creds_lock:
            if self._creds.valid:
                return
            try:
                self._creds.refresh(Request())
            except RefreshError as e:
                raise GmailAuthError(str(e)[:200]) from e
            if self._on_refresh:
                self._on_refresh(self._creds.to_json())

    def _svc(self):
        self._ensure_creds()
        if not hasattr(self._local, "svc"):
            self._local.svc = build("gmail", "v1", credentials=self._creds, cache_discovery=False)
        return self._local.svc

    def _exec(self, req):
        try:
            return req.execute(num_retries=5)  # exponential backoff on 429/5xx built in
        except RefreshError as e:
            raise GmailAuthError(str(e)[:200]) from e
        except HttpError as e:
            if e.resp.status in (401, 403) and "insufficient" not in str(e).lower():
                raise GmailAuthError(f"HTTP {e.resp.status}") from e
            raise

    def list_ids(self, query: str, cancel: threading.Event | None = None) -> list[str]:
        ids: list[str] = []
        token = None
        while True:
            if cancel and cancel.is_set():
                break
            resp = self._exec(
                self._svc().users().messages().list(userId="me", q=query, maxResults=500, pageToken=token)
            )
            ids += [m["id"] for m in resp.get("messages", [])]
            token = resp.get("nextPageToken")
            if not token:
                break
        return ids

    def _get(self, mid: str) -> RawMessage | None:
        try:
            msg = self._exec(self._svc().users().messages().get(userId="me", id=mid, format="full"))
        except HttpError as e:
            if e.resp.status == 404:
                return None
            raise
        return to_raw_message(self.account, msg)

    def fetch(self, ids: list[str], cancel: threading.Event | None = None,
              progress: Callable[[int], None] | None = None) -> Iterator[RawMessage | Exception]:
        done = 0
        with ThreadPoolExecutor(max_workers=FETCH_THREADS) as ex:
            futs = [ex.submit(self._get, i) for i in ids]
            for f in as_completed(futs):
                if cancel and cancel.is_set():
                    for x in futs:
                        x.cancel()
                    break
                done += 1
                if progress:
                    progress(done)
                try:
                    r = f.result()
                except GmailAuthError:
                    for x in futs:
                        x.cancel()
                    raise
                except Exception as e:  # noqa: BLE001
                    yield e
                    continue
                if r is not None:
                    yield r
