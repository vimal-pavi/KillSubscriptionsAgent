import asyncio
import urllib.error
import urllib.request

from killsubs.oauth_loopback import LoopbackReceiver


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


async def test_receives_redirect_and_closes():
    seen = []

    async def cb(url):
        seen.append(url)
        return True, "Connected."

    rx = LoopbackReceiver(cb, timeout=30)
    port = await rx.start()
    status, body = await asyncio.to_thread(_get, f"http://127.0.0.1:{port}/favicon.ico")
    assert status == 404 and not seen
    status, body = await asyncio.to_thread(_get, f"http://127.0.0.1:{port}/?state=s&code=c&scope=x")
    assert status == 200 and "Gmail connected" in body
    assert seen == [f"http://127.0.0.1:{port}/?state=s&code=c&scope=x"]
    await asyncio.sleep(1.3)
    assert rx._server is None  # stopped itself after success


async def test_failure_page():
    async def cb(url):
        return False, "This link is unknown or expired."

    rx = LoopbackReceiver(cb, timeout=30)
    port = await rx.start()
    status, body = await asyncio.to_thread(_get, f"http://127.0.0.1:{port}/?state=s&code=c")
    assert status == 400 and "expired" in body
    await rx.close()
