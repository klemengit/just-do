"""Public listener: which listener a request came in on, the path allowlist,
response headers, request size limit, and the in-memory login limits.

The server runs two listeners in one process (see app.main). The one for the
internet is wrapped with `mark_public`, which sets `scope["todo_public"]`. That
flag comes from the listener, never from a request header. `Gate` is the outer
layer of the app; on a public request it answers 404 for everything the
allowlist below does not name.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque

from uvicorn.protocols.http.h11_impl import H11Protocol

log = logging.getLogger("todo.public")
LOGGED_STATUSES = (401, 404, 408, 413, 429)  # public responses that go to the journal


def setup_public_log() -> None:
    """Let the INFO lines of `todo.public` (public refusals, sign-in events) reach the journal; the root logger drops them."""
    if not log.handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(levelname)s todo.public: %(message)s"))
        log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False


class _NoQuery(logging.Filter):
    """The uvicorn access line gets the path only: a query string can hold private values."""

    def filter(self, record: logging.LogRecord) -> bool:
        a = record.args
        if isinstance(a, tuple) and len(a) == 5 and isinstance(a[2], str) and "?" in a[2]:
            record.args = (a[0], a[1], a[2].split("?", 1)[0] + "?...", *a[3:])
        return True


def hide_query_in_access_log() -> None:
    """Call after the uvicorn Config objects exist (they reset the log setup)."""
    lg = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _NoQuery) for f in lg.filters):
        lg.addFilter(_NoQuery())


# --- allowlist --------------------------------------------------------------

_ID = r"[^/]+"
_PUBLIC_API: list[tuple[str, str]] = [
    # (methods, path regex); methods are space separated
    ("POST", r"/api/login"),
    ("POST", r"/api/login/pending"),
    ("POST", r"/api/logout"),
    ("GET PATCH", r"/api/me"),
    ("POST", r"/api/me/tasks"),
    ("GET", r"/api/me/devices"),
    ("DELETE", rf"/api/me/devices/{_ID}"),
    ("GET", r"/api/users"),
    ("GET", r"/api/stores"),
    ("GET PUT", r"/api/store-set"),
    ("GET", r"/api/push/key"),
    ("POST DELETE", r"/api/push/subscribe"),
    ("GET", r"/api/events"),
    ("POST", r"/api/sync"),
    ("POST", rf"/api/lists/{_ID}/members"),
    ("DELETE", rf"/api/lists/{_ID}/members/{_ID}"),
    ("POST", r"/api/client-log"),
    ("POST", r"/api/cal/sync"),
    ("POST", rf"/api/cal/calendars/{_ID}/members"),
    ("DELETE", rf"/api/cal/calendars/{_ID}/members/{_ID}"),
    ("GET", r"/api/cal/config"),
    ("GET PUT", r"/api/cal/reminders"),
    ("POST", r"/api/cal/reminders/snooze"),
    ("POST", r"/api/cal/reminders/test"),
    # Calendars of an already connected account: list, choose, refresh. Connecting or removing an account is closed.
    ("GET", r"/api/cal/sources"),
    ("PUT", rf"/api/cal/sources/{_ID}/calendars"),
    ("POST", rf"/api/cal/sources/{_ID}/refresh"),
    # Page shown by the "Reset app" link of the error bar.
    ("GET HEAD", r"/reset"),
]
PUBLIC_API = [(frozenset(m.split()), re.compile(p)) for m, p in _PUBLIC_API]

PUBLIC_STATIC_DIRS = ("todo", "calendar")  # served under /<dir>/ (the apps' files, icons, manifests, workers)


def public_allows(method: str, path: str) -> bool:
    """True if the public listener serves this request; everything else is a 404."""
    method = method.upper()
    if path.startswith("/api/") or path == "/api":
        return any(method in ms and rx.fullmatch(path) for ms, rx in PUBLIC_API)
    if method not in ("GET", "HEAD"):
        return False
    if path == "/reset":
        return True
    if path == "/":  # redirects to /todo/
        return True
    parts = path.split("/")[1:]
    if any(p in ("..", ".") or "\\" in p or "\0" in p for p in parts):
        return False
    return parts[0] in PUBLIC_STATIC_DIRS


# --- headers ----------------------------------------------------------------

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'self'; object-src 'none'; form-action 'self'"
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
HSTS = "max-age=31536000"  # public listener only; no includeSubDomains, the host is a shared tailnet name
PUBLIC_MAX_BODY = 1024 * 1024
PRIVATE_MAX_BODY = 8 * 1024 * 1024  # tailnet listener: no request body bigger than this is read into memory
SMALL_BODY = 64 * 1024  # sign-in and the error log: anyone can send these, signed in or not
SMALL_BODY_PATHS = ("/api/login", "/api/login/pending", "/api/client-log")
PUBLIC_BODY_SEC = 10.0  # a request body that is not complete after this long is dropped (408)
PUBLIC_MAX_PER_ADDRESS = 20  # open requests per client address
LOOPBACK = ("127.0.0.1", "::1")  # behind the local proxy all connections come from here: no per-address limit
LOOPBACK_LIST = "127.0.0.1,::1"  # the only peers whose X-Forwarded-For / -Proto uvicorn believes


class Gate:
    """Outermost ASGI layer: allowlist, body limit and headers."""

    def __init__(self, app, on_not_found=None, body_sec: float | None = None, per_address: int | None = None):
        self.app = app
        self.on_not_found = on_not_found  # called with the path of each public probe that got 404
        self.body_sec = PUBLIC_BODY_SEC if body_sec is None else body_sec
        self.per_address = PUBLIC_MAX_PER_ADDRESS if per_address is None else per_address
        self.open_requests: dict[str, int] = {}  # public requests in progress per client address

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        public = bool(scope.get("todo_public"))
        if scope["type"] == "websocket":
            if public:
                await send({"type": "websocket.close", "code": 1008})
                return
            await self.app(scope, receive, send)
            return

        allowed = public and public_allows(scope["method"], scope["path"])

        async def send_h(message):
            if message["type"] == "http.response.start":
                if public and message["status"] in LOGGED_STATUSES:
                    self._note(scope, message["status"], allowed)
                headers = [(k, v) for k, v in message.get("headers", [])]
                have = {k.lower() for k, _ in headers}
                add = {k: v for k, v in SECURITY_HEADERS.items() if k.lower().encode() not in have}
                if public:
                    add["Strict-Transport-Security"] = HSTS
                    if scope["path"].startswith("/api/"):  # nothing private may sit in a cache on the way
                        headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                        add["Cache-Control"] = "no-store"
                ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
                if ctype.startswith(b"text/html") and b"content-security-policy" not in have:
                    add["Content-Security-Policy"] = CSP
                for k, v in add.items():
                    headers.append((k.lower().encode(), v.encode()))
                message = {**message, "headers": headers}
            await send(message)

        if public:
            if not allowed:
                await _respond(send_h, 404, {"detail": "not found"})
                return
            client = scope.get("client")
            addr = client[0] if client else "?"
            counted = addr not in LOOPBACK
            if counted:
                if self.open_requests.get(addr, 0) >= self.per_address:
                    await _respond(send_h, 429, {"detail": "too many requests"})
                    return
                self.open_requests[addr] = self.open_requests.get(addr, 0) + 1
            try:
                await self._serve_limited(scope, receive, send_h, PUBLIC_MAX_BODY, self.body_sec)
            finally:
                if counted:
                    n = self.open_requests.get(addr, 1) - 1
                    if n > 0:
                        self.open_requests[addr] = n
                    else:
                        self.open_requests.pop(addr, None)
            return
        await self._serve_limited(scope, receive, send_h, PRIVATE_MAX_BODY, None)

    async def _serve_limited(self, scope, receive, send_h, limit: int, body_sec: float | None) -> None:
        """Run the app for a public request with limits on the body: size, and time (a body that
        trickles in, or never ends, would hold one of the few open slots)."""
        has_body = scope["method"] in ("POST", "PUT", "PATCH", "DELETE") or any(
            k in (b"content-length", b"transfer-encoding") for k, _ in scope["headers"])
        if scope["path"] in SMALL_BODY_PATHS:
            limit = min(limit, SMALL_BODY)
        try:
            declared = int(dict(scope["headers"]).get(b"content-length", b"0") or 0)
        except ValueError:
            declared = 0
        if declared > limit:
            await _respond(send_h, 413, {"detail": "too large"}, close=True)
            return
        deadline = time.monotonic() + (body_sec or 0)
        seen = 0
        body_done = not has_body
        timed_out = False

        async def send_g(message):
            if not timed_out:  # after the 408 the app's own answer (it saw a disconnect) is dropped
                await send_h(message)

        async def receive_limited():
            nonlocal seen, body_done, timed_out
            if body_done:
                return await receive()
            try:
                msg = await asyncio.wait_for(receive(), max(deadline - time.monotonic(), 0.001) if body_sec else None)
            except TimeoutError:
                timed_out = True
                await _respond(send_h, 408, {"detail": "request body too slow"}, close=True)
                return {"type": "http.disconnect"}
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > limit:  # chunked body without a length, or more than it said
                    timed_out = True  # the app's own answer (it saw a disconnect) is dropped
                    await _respond(send_h, 413, {"detail": "too large"}, close=True)
                    return {"type": "http.disconnect"}
                if not msg.get("more_body"):
                    body_done = True
            return msg

        try:
            await self.app(scope, receive_limited, send_g)
        except Exception:
            if not timed_out:
                raise

    def _note(self, scope, status: int, allowed: bool) -> None:
        """Journal line for a refused public request (path only: no query string, no body)."""
        path = "".join(c for c in scope["path"] if c.isprintable())[:100]
        client = scope.get("client")
        log.info("public %d %s %s from %s", status, scope["method"], path, client[0] if client else "?")
        # Probing is what the count is for: allowlist misses and unknown pages, not an API 404 a signed-in app gets.
        if status == 404 and self.on_not_found and (not allowed or not scope["path"].startswith("/api/")):
            try:
                self.on_not_found(scope["path"])
            except Exception:  # noqa: BLE001
                log.exception("could not count a 404")


async def _respond(send, status: int, body: dict, close: bool = False) -> None:
    raw = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]
    if close:
        headers.append((b"connection", b"close"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": raw})


class PublicProtocol(H11Protocol):
    """HTTP protocol of the public listener: limits on connections themselves.

    - A connection that does not finish its request headers within `HEADER_SEC` is closed.
    - A client address that is not the local proxy may hold at most `MAX_CONNECTIONS` connections.
    Behind the local proxy every connection comes from 127.0.0.1, so only the first limit helps there
    (the second one is for a listener that internet clients reach directly).
    """

    HEADER_SEC = 10.0
    MAX_CONNECTIONS = 30
    counts: dict[str, int] = {}

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        self._addr = self.client[0] if self.client else None
        self._counted = False
        self._header_timer = None
        if self._addr is not None and self._addr not in LOOPBACK:
            if self.counts.get(self._addr, 0) >= self.MAX_CONNECTIONS:
                transport.close()
                return
            self.counts[self._addr] = self.counts.get(self._addr, 0) + 1
            self._counted = True
        self._arm()

    def _arm(self) -> None:
        if self._header_timer is None:
            self._header_timer = asyncio.get_running_loop().call_later(self.HEADER_SEC, self._too_slow)

    def _disarm(self) -> None:
        if self._header_timer is not None:
            self._header_timer.cancel()
            self._header_timer = None

    def _too_slow(self) -> None:
        self._header_timer = None
        log.info("public connection closed: request headers not complete after %d s (from %s)", self.HEADER_SEC, self._addr)
        self.transport.close()

    def data_received(self, data: bytes) -> None:
        before = self.cycle
        if before is None or before.response_complete:  # waiting for a request, not for the body of one
            self._arm()
        super().data_received(data)
        if self.cycle is not before:  # a request was parsed: its headers are complete
            self._disarm()

    def connection_lost(self, exc) -> None:
        self._disarm()
        if self._counted:
            self._counted = False
            n = self.counts.get(self._addr, 1) - 1
            if n > 0:
                self.counts[self._addr] = n
            else:
                self.counts.pop(self._addr, None)
        super().connection_lost(exc)


def mark_public(app):
    """Wrap the app for the public listener: every request on it is public."""

    async def public_app(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "todo_public": True}
        await app(scope, receive, send)

    return public_app


# --- addresses and device labels ---------------------------------------------


def coarse_ip(host: str | None) -> str | None:
    """IPv4 as its /24, IPv6 as its /48; anything else as is."""
    import ipaddress

    if not host:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host[:64]
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    net = ipaddress.ip_network(f"{ip}/{24 if ip.version == 4 else 48}", strict=False)
    return str(net)


def ua_summary(ua: str | None) -> str:
    """"Android Chrome" style label from a User-Agent string."""
    ua = ua or ""
    os_ = next((n for k, n in (("Android", "Android"), ("iPhone", "iOS"), ("iPad", "iOS"), ("Windows", "Windows"),
                               ("Mac OS X", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux")) if k in ua), "")
    br = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
                              ("Safari/", "Safari")) if k in ua), "")
    return " ".join(x for x in (os_, br) if x) or "Unknown device"


def clean_label(text: str, limit: int = 60) -> str:
    return "".join(c for c in text if c.isprintable()).strip()[:limit]


# --- limits (in memory; the server is a single process) ----------------------


class LoginThrottle:
    """Wrong-password limits.

    Three counters per attempt, each with `limit` failures within `window` seconds before it locks:
    - this username from this address (`user_limit`): guessing at one account from one place;
    - this address, any username (`ip_limit`);
    - this username from any address (`user_total_limit`, much higher and locking for at most 5 minutes):
      guessing spread over many addresses. A stranger must hold many addresses to lock a user out,
      and cannot do it from one.
    The lock doubles with every repeat (30 s, 60 s, ... up to 1 h; 5 min for the third counter). While a
    counter is locked, even a correct password gets 429, so the lock leaks nothing.
    """

    MAX_LOCK = {"up": 3600, "ip": 3600, "u": 300}

    def __init__(self, user_limit=5, ip_limit=10, window=900.0, clock=time.monotonic, user_total_limit=40):
        self.limits = {"up": user_limit, "ip": ip_limit, "u": user_total_limit}
        self.window, self.clock = window, clock
        self.state: dict[str, dict] = {}
        self.inflight: dict[str, int] = {}  # attempts being checked right now, per key

    @staticmethod
    def _keys(user: str, ip: str) -> tuple[str, str, str]:
        return (f"up:{user}|{ip}", f"ip:{ip}", f"u:{user}")

    def begin(self, user: str, ip: str) -> int:
        """Start one attempt: seconds to wait, or 0 and the attempt counts as in flight until `end`.

        Failures plus attempts in flight count against the limit, so a burst of parallel
        guesses is cut off before the password hashing, not after it."""
        wait = self.retry_after(user, ip)
        if wait:
            return wait
        now = self.clock()
        keys = self._keys(user, ip)
        for key in keys:
            e = self.state.get(key)
            recent = sum(1 for t in e["fails"] if now - t <= self.window) if e else 0
            if recent + self.inflight.get(key, 0) >= self.limits[key.split(":", 1)[0]]:
                return 5
        for key in keys:
            self.inflight[key] = self.inflight.get(key, 0) + 1
        return 0

    def end(self, user: str, ip: str) -> None:
        for key in self._keys(user, ip):
            n = self.inflight.get(key, 0) - 1
            if n > 0:
                self.inflight[key] = n
            else:
                self.inflight.pop(key, None)

    def _entry(self, key: str) -> dict:
        e = self.state.get(key)
        if e is None:
            if len(self.state) > 20000:  # drop the idle ones; a flood of random names must not grow memory
                now = self.clock()
                for k in [k for k, v in self.state.items() if v["locked"] < now and (not v["fails"] or now - v["fails"][-1] > self.window)]:
                    del self.state[k]
            e = self.state[key] = {"fails": deque(), "locked": 0.0, "strikes": 0}
        return e

    def retry_after(self, user: str, ip: str) -> int:
        """Seconds until a login attempt is allowed again; 0 when it is allowed now."""
        now = self.clock()
        wait = 0.0
        for key in self._keys(user, ip):
            e = self.state.get(key)
            if e and e["locked"] > now:
                wait = max(wait, e["locked"] - now)
        return int(wait) + 1 if wait > 0 else 0

    def fail(self, user: str, ip: str) -> None:
        now = self.clock()
        for key in self._keys(user, ip):
            kind = key.split(":", 1)[0]
            e = self._entry(key)
            while e["fails"] and now - e["fails"][0] > self.window:
                e["fails"].popleft()
            if e["strikes"] and now - e["locked"] > self.window * 2:
                e["strikes"] = 0
            e["fails"].append(now)
            if len(e["fails"]) >= self.limits[kind]:
                e["strikes"] += 1
                e["locked"] = now + min(30 * 2 ** (e["strikes"] - 1), self.MAX_LOCK[kind])
                e["fails"].clear()

    def success(self, user: str, ip: str | None = None) -> None:
        """A correct password clears the counters of that username (from this address, and from all)."""
        self.state.pop(f"u:{user}", None)
        if ip is not None:
            self.state.pop(f"up:{user}|{ip}", None)


class RateLimit:
    """At most `limit` events per `seconds` per key."""

    def __init__(self, limit: int, seconds: float, clock=time.monotonic):
        self.limit, self.seconds, self.clock = limit, seconds, clock
        self.hits: dict[str, deque] = {}

    def allow(self, key: str) -> bool:
        now = self.clock()
        q = self.hits.setdefault(key, deque())
        while q and now - q[0] > self.seconds:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        if len(self.hits) > 20000:
            for k in [k for k, v in self.hits.items() if not v or now - v[-1] > self.seconds]:
                del self.hits[k]
        return True
