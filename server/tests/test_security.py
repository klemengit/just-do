import asyncio
import socket

import httpx
import pytest

from todo_server.cal import mirror, netguard, providers


def guarded(handler):
    return httpx.AsyncClient(
        follow_redirects=True, transport=netguard.GuardedTransport(httpx.MockTransport(handler))
    )


def public_dns(monkeypatch, table):
    real = socket.getaddrinfo

    def fake(host, port, **k):
        if host in table:
            return [(0, 0, 0, "", (table[host], port))]
        return real(host, port, **k)

    monkeypatch.setattr(socket, "getaddrinfo", fake)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1/a.ics", "http://10.1.2.3/a.ics", "http://169.254.169.254/latest", "http://[::1]/a.ics"],
)
def test_private_targets_refused(url):
    seen = []

    async def go():
        async with guarded(lambda r: seen.append(r) or httpx.Response(200)) as c:
            with pytest.raises(netguard.BlockedAddress):
                await c.get(url)

    asyncio.run(go())
    assert seen == []


def test_redirect_to_loopback_refused(monkeypatch):
    public_dns(monkeypatch, {"feed.example.com": "93.184.216.34"})
    seen = []

    def handler(r):
        seen.append(r)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:8000/api/x"})

    async def go():
        async with guarded(handler) as c:
            with pytest.raises(netguard.BlockedAddress):
                await c.get("https://feed.example.com/a.ics")

    asyncio.run(go())
    assert len(seen) == 1  # the second hop never reached the transport


def test_public_request_is_pinned(monkeypatch):
    public_dns(monkeypatch, {"feed.example.com": "93.184.216.34"})
    seen = []

    async def go():
        async with guarded(lambda r: seen.append(r) or httpx.Response(200, text="ok")) as c:
            return await c.get("https://feed.example.com/a.ics")

    assert asyncio.run(go()).text == "ok"
    r = seen[0]
    assert r.url.host == "93.184.216.34"
    assert r.headers["host"] == "feed.example.com"
    assert r.extensions["sni_hostname"] == "feed.example.com"


def test_add_source_private_url_is_422(ana, monkeypatch):
    monkeypatch.undo()  # keep the real guarded client
    r = ana.post("/api/cal/sources", {"kind": "ics", "url": "http://127.0.0.1:9/a.ics"})
    assert r.status_code == 422
    r = ana.post("/api/cal/sources", {"kind": "caldav", "server": "https://169.254.169.254", "username": "u", "password": "p"})
    assert r.status_code == 422


def test_security_headers(tc):
    for path in ("/api/health", "/", "/nope"):
        r = tc.get(path)
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert r.headers["x-frame-options"] == "DENY"
    r = tc.get("/")
    if "text/html" in r.headers.get("content-type", ""):
        assert "script-src 'self'" in r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_security_headers_on_html(env):
    tc, _, tmp = env
    (tmp / "web" / "todo").mkdir(parents=True)
    (tmp / "web" / "todo" / "index.html").write_text("<p>hi</p>")
    r = tc.get("/todo/")
    assert r.headers["content-security-policy"].startswith("default-src 'self'")
    assert r.headers["x-frame-options"] == "DENY"


def test_tests_dirs_not_served(env):
    tc, _, tmp = env
    web = tmp / "web"
    (web / "tests").mkdir(parents=True)
    (web / "calendar" / "tests").mkdir(parents=True)
    (web / "todo").mkdir()
    (web / "todo" / "index.html").write_text("shell")
    (web / "tests" / "a.js").write_text("secret")
    (web / "calendar" / "tests" / "b.js").write_text("secret")
    assert tc.get("/tests/a.js").status_code == 404
    assert tc.get("/calendar/tests/b.js").status_code == 404
