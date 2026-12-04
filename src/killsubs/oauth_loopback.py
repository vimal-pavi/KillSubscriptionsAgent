"""One-shot loopback HTTP listener for Google's OAuth redirect.

Binds to 127.0.0.1 only (never reachable from the network), on a random port, for one
/connect attempt. When the browser on this machine is redirected to
http://127.0.0.1:<port>/?state=...&code=..., we hand the URL to a callback and show a
"you can close this tab" page. It stops itself after success or after the timeout.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable
from urllib.parse import parse_qs, urlparse

log = logging.getLogger(__name__)

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>KillSubs</title><body style="font-family:-apple-system,system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem">
<h2>{title}</h2><p>{body}</p></body>"""


class LoopbackReceiver:
    def __init__(self, on_redirect: Callable[[str], Awaitable[tuple[bool, str]]], timeout: float = 600):
        self._on_redirect = on_redirect
        self._timeout = timeout
        self._server: asyncio.base_events.Server | None = None
        self._done = False
        self.port: int | None = None
        self._expiry: asyncio.Task | None = None

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, host="127.0.0.1", port=0)
        self.port = self._server.sockets[0].getsockname()[1]
        self._expiry = asyncio.create_task(self._expire())
        return self.port

    async def _expire(self) -> None:
        await asyncio.sleep(self._timeout)
        await self.close()

    async def close(self) -> None:
        if self._server:
            self._server.close()
            self._server = None
        if self._expiry and self._expiry is not asyncio.current_task():
            self._expiry.cancel()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            # drain headers
            while True:
                h = await asyncio.wait_for(reader.readline(), 10)
                if h in (b"\r\n", b"\n", b""):
                    break
            parts = line.split()
            path = parts[1] if len(parts) >= 2 and parts[0] == "GET" else "/"
            q = parse_qs(urlparse(path).query)
            if self._done or not (("code" in q and "state" in q) or "error" in q):
                await self._reply(writer, 404, "Nothing here", "This page is only used while connecting Gmail.")
                return
            ok, message = await self._on_redirect(f"http://127.0.0.1:{self.port}{path}")
            if ok:
                self._done = True
                await self._reply(writer, 200, "✅ Gmail connected", message + " You can close this tab and go back to Telegram.")
                asyncio.get_running_loop().call_later(1, lambda: asyncio.ensure_future(self.close()))
            else:
                await self._reply(writer, 400, "❌ Not connected", message)
        except Exception:  # noqa: BLE001
            log.exception("loopback handler")
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, code: int, title: str, body: str) -> None:
        from html import escape

        html = PAGE.format(title=escape(title), body=escape(body)).encode()
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found"}[code]
        writer.write(f"HTTP/1.1 {code} {reason}\r\nContent-Type: text/html; charset=utf-8\r\n"
                     f"Content-Length: {len(html)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + html)
        await writer.drain()
