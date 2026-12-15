"""Replace bare URLs in item text with markdown links titled by the page title.

The fetch runs in a background thread after the write is committed. The title is
only applied when the item text is still the one the fetch started with.
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import logging
import re
import socket
import ssl
import time
from concurrent.futures import Future, ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from . import db

log = logging.getLogger("todo_server.links")

MAX_BYTES = 256 * 1024
MAX_REDIRECTS = 3
TIMEOUT = 5.0
MAX_TITLE = 80
MAX_URLS = 3
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# A markdown link (skipped) or a bare URL (group "url").
_TOKEN = re.compile(r"\[[^\]]*\]\([^)\s]*\)|(?P<url>https?://[^\s<>\[\]]+)", re.I)
_TRAIL = ".,;:!?'\""


class UnsafeURL(Exception):
    pass


def split_trailing(raw: str) -> tuple[str, str]:
    """Split trailing punctuation (and an unbalanced ')') off a matched URL."""
    url = raw
    while url and (url[-1] in _TRAIL or (url[-1] == ")" and url.count(")") > url.count("("))):
        url = url[:-1]
    return url, raw[len(url):]


def bare_urls(text: str) -> list[str]:
    """Distinct bare http(s) URLs in text, in order, not part of a markdown link."""
    out: list[str] = []
    for m in _TOKEN.finditer(text):
        if m.group("url"):
            url, _ = split_trailing(m.group("url"))
            if urlsplit(url).netloc and url not in out:
                out.append(url)
    return out


def escape_title(title: str) -> str:
    return title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def rewrite(text: str, titles: dict[str, str]) -> str:
    """Replace each bare URL that has a title with [title](url)."""

    def sub(m: re.Match) -> str:
        if not m.group("url"):
            return m.group(0)
        url, tail = split_trailing(m.group("url"))
        title = titles.get(url)
        if not title:
            return m.group(0)
        return f"[{escape_title(title)}]({url.replace('(', '%28').replace(')', '%29')}){tail}"

    return _TOKEN.sub(sub, text)


# --- parsing ----------------------------------------------------------------


class _TitleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.og = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title" and not self.title:
            self._in_title = True
        elif tag == "meta":
            a = dict(attrs)
            if (a.get("property") or a.get("name") or "").lower() == "og:title" and not self.og:
                self.og = a.get("content") or ""

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def clean_title(s: str) -> str:
    s = re.sub(r"\s+", " ", html.unescape(s)).strip()
    if len(s) > MAX_TITLE:
        s = s[: MAX_TITLE - 1].rstrip() + "…"
    return s


def parse_title(body: str) -> str | None:
    p = _TitleParser()
    try:
        p.feed(body)
        p.close()
    except Exception:  # malformed HTML: use what was found so far
        pass
    return clean_title(p.title) or clean_title(p.og) or None


# --- safe fetching ----------------------------------------------------------


def resolve_public(host: str, port: int) -> str:
    """Return one global IP for host; raise UnsafeURL if any address is not global."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise UnsafeURL(f"cannot resolve {host}") from e
    ips = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:  # private, loopback, link-local, CGNAT 100.64/10, reserved
            raise UnsafeURL(f"non-public address {ip}")
        ips.append(str(ip))
    if not ips:
        raise UnsafeURL("no address")
    return ips[0]


class _Pinned:
    """Connect to a pre-checked IP, so DNS cannot change between check and connect."""

    pinned_ip = ""

    def _open(self):
        return socket.create_connection((self.pinned_ip, self.port), self.timeout)


class _HTTP(_Pinned, http.client.HTTPConnection):
    def connect(self):
        self.sock = self._open()


class _HTTPS(_Pinned, http.client.HTTPSConnection):
    def connect(self):
        self.sock = ssl.create_default_context().wrap_socket(self._open(), server_hostname=self.host)


def _get(url: str, deadline: float):
    """One GET without following redirects. Returns (status, headers, body bytes)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeURL("scheme")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    ip = resolve_public(parts.hostname, port)
    cls = _HTTPS if parts.scheme == "https" else _HTTP
    conn = cls(parts.hostname, port, timeout=max(0.5, min(TIMEOUT, deadline - time.monotonic())))
    conn.pinned_ip = ip
    try:
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request(
            "GET",
            path,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                "Accept-Language": "en-US,en;q=0.8",
                "Accept-Encoding": "identity",
            },
        )
        r = conn.getresponse()
        headers = {k.lower(): v for k, v in r.getheaders()}
        body = b""
        if r.status < 300 or r.status >= 400:
            if "html" in headers.get("content-type", "").lower():
                while len(body) < MAX_BYTES and time.monotonic() < deadline:
                    chunk = r.read(min(16384, MAX_BYTES - len(body)))
                    if not chunk:
                        break
                    body += chunk
        return r.status, headers, body
    finally:
        conn.close()


def _decode(body: bytes, content_type: str) -> str:
    m = re.search(r"charset=([\w-]+)", content_type, re.I)
    enc = m.group(1) if m else None
    if enc is None:
        m2 = re.search(rb"charset=[\"']?([\w-]+)", body[:4096], re.I)
        enc = m2.group(1).decode("ascii", "ignore") if m2 else "utf-8"
    try:
        return body.decode(enc, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def fetch_title(url: str) -> str | None:
    """Page title of url, or None. Follows up to 3 redirects, re-checking each hop."""
    deadline = time.monotonic() + TIMEOUT * 2
    try:
        for _ in range(MAX_REDIRECTS + 1):
            status, headers, body = _get(url, deadline)
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                url = urljoin(url, headers["location"])
                continue
            if status != 200 or not body:
                return None
            return parse_title(_decode(body, headers.get("content-type", "")))
    except (UnsafeURL, OSError, http.client.HTTPException, ValueError) as e:
        log.info("no title for %s: %s", url, e)
    return None


# --- background job ---------------------------------------------------------

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="links")
_futures: list[Future] = []


def drain() -> None:
    """Wait for queued jobs (used by tests)."""
    for f in list(_futures):
        f.result()
    _futures.clear()


def process(db_path: str | Path, item_id: str, text: str) -> bool:
    """Fetch titles for the bare URLs in text and store the rewritten text. True if stored."""
    titles = {}
    for u in bare_urls(text)[:MAX_URLS]:
        t = fetch_title(u)
        if t:
            titles[u] = t
    if not titles:
        return False
    new = rewrite(text, titles).strip()
    if new == text:
        return False
    from . import sync  # late import: sync calls into the hook set by the app

    conn = db.connect(db_path)
    try:
        with db.tx(conn):
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None or row["text"] != text:  # edited meanwhile: leave it
                return False
            ts = max(db.now_ms(), db.field_ts_of(row).get("text", 0) + 1)
            sync._lww(conn, "items", row, ts, {"text": new})
        return True
    finally:
        conn.close()


def schedule(db_path: str | Path, item_id: str, text: str) -> None:
    if not bare_urls(text):
        return

    def job():
        try:
            process(db_path, item_id, text)
        except Exception:
            log.exception("link title job failed")

    _futures.append(_pool.submit(job))
    if len(_futures) > 200:
        _futures[:] = [f for f in _futures if not f.done()]
