"""Shared helpers for the calendar source providers (pure, no I/O)."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit


class ProviderError(Exception):
    """A provider failed. The message is shown to the user."""


class ReauthRequired(ProviderError):
    """The OAuth grant was revoked or expired; the user must connect again."""


class Transient(ProviderError):
    """A write failed for a reason that may go away (network, 5xx, 429): retry later."""


class WriteDenied(ProviderError):
    """The grant does not allow writing (missing OAuth scope): reconnect to allow editing."""


class Conflict(ProviderError):
    """The remote event changed since we last saw it (ETag mismatch, HTTP 412).

    `updated_ms` is the remote last-modified time when known, else None.
    """

    def __init__(self, msg: str = "changed on the server", updated_ms: int | None = None):
        super().__init__(msg)
        self.updated_ms = updated_ms


def write_error(resp, what: str) -> ProviderError:
    """The error to raise for a failed write response (not 2xx)."""
    msg = f"{what} ({error_message(resp)})"
    if resp.status_code == 412:
        return Conflict(msg)
    if resp.status_code == 429 or resp.status_code >= 500:
        return Transient(msg)
    return ProviderError(msg)


# ---------------------------------------------------------------- time ----

async def limited_request(client, method: str, url: str, *, max_bytes: int, deadline: float,
                          what: str = "the server", **kw):
    """Send a request and read the answer with a cap on the decompressed bytes and a total time limit.

    Returns an httpx.Response with the body in memory. A bigger or slower answer raises ProviderError.
    """
    import asyncio

    import httpx

    async def go():
        async with client.stream(method, url, **kw) as resp:
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    raise ProviderError(f"{what} is bigger than {max_bytes // (1024 * 1024)} MB")
            headers = [(k, v) for k, v in resp.headers.multi_items()
                       if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
            return httpx.Response(resp.status_code, headers=headers, content=bytes(body), request=resp.request)

    try:
        async with asyncio.timeout(deadline):
            return await go()
    except TimeoutError:
        raise ProviderError(f"{what} took longer than {int(deadline)} s") from None
    except httpx.HTTPError as exc:
        raise ProviderError(f"Could not fetch {what}: {exc}") from exc


def to_utc(dt: datetime) -> datetime:
    """Aware UTC datetime; a naive value is taken as UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_utc(dt: datetime) -> str:
    return to_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_date(d: date) -> str:
    """Calendar date from its own components; never shifted through UTC."""
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"


def parse_rfc3339(s: str) -> datetime:
    """RFC 3339 / Graph timestamp (any fraction length, optional Z) to aware UTC."""
    s = s.strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s)
    if not m:
        raise ValueError(f"bad timestamp: {s!r}")
    base, _frac, zone = m.groups()
    dt = datetime.strptime(base, "%Y-%m-%dT%H:%M:%S")
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        off = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        return (dt - sign * off).replace(tzinfo=timezone.utc)
    return dt.replace(tzinfo=timezone.utc)


# ------------------------------------------------------ text conversion ----

MAX_RAW_TEXT_LEN = 20000


def _cap(raw) -> str:
    s = "" if raw is None else str(raw)
    return s[:MAX_RAW_TEXT_LEN]


_HTML_TAG_RE = re.compile(
    r"</?(?:a|b|i|u|s|em|strong|p|div|span|br|hr|ul|ol|li|dl|dt|dd|table|thead"
    r"|tbody|tfoot|tr|td|th|h[1-6]|blockquote|pre|code|img|font|small|sub|sup"
    r"|caption|center|figure|section|article|o:p)(?:\s[^<>]*)?/?>",
    re.I,
)
_NAMED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": " "}
_ENTITY_RE = re.compile(r"&(amp|lt|gt|quot|apos|nbsp|#\d+|#x[0-9a-fA-F]+);")


def _looks_like_html(s: str) -> bool:
    return _HTML_TAG_RE.search(s) is not None


def _decode_entities_once(s: str) -> str:
    def rep(m: re.Match) -> str:
        ref = m.group(1)
        if ref in _NAMED:
            return _NAMED[ref]
        code = int(ref[2:], 16) if ref[1] in "xX" else int(ref[1:])
        if code == 0 or code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            return m.group(0)
        return chr(code)

    return _ENTITY_RE.sub(rep, s)


_DROP_TAGS = ("script", "style", "head", "title")
_DROP_OPEN_RE = re.compile(r"<(script|style|head|title)(?![A-Za-z0-9_])[^<>]*>", re.I)


def _strip_drop_with_content(s: str) -> str:
    """Drop script/style/head/title with content; an opener with no closer
    anywhere after it is left alone and does not affect later tags."""
    out: list[str] = []
    i = 0
    pos = 0
    while True:
        m = _DROP_OPEN_RE.search(s, pos)
        if not m:
            break
        tag = m.group(1).lower()
        closer = re.compile(r"</" + tag + r"\s*>", re.I).search(s, m.end())
        if not closer:
            pos = m.start() + 1
            continue
        out.append(s[i:m.start()])
        i = pos = closer.end()
    out.append(s[i:])
    return "".join(out)


def _strip_comments(s: str) -> str:
    out: list[str] = []
    i = 0
    while True:
        start = s.find("<!--", i)
        if start == -1:
            break
        end = s.find("-->", start + 4)
        if end == -1:
            break
        out.append(s[i:start])
        i = end + 3
    out.append(s[i:])
    return "".join(out)


_NEWLINE_TAG_RE = re.compile(r"</?(?:br|p|div|tr|h[1-6]|table|ul|ol)(?:\s[^<>]*)?/?>", re.I)
_LI_OPEN_RE = re.compile(r"<li(?:\s[^<>]*)?>", re.I)
_LI_CLOSE_RE = re.compile(r"</li\s*>", re.I)
_TD_CLOSE_RE = re.compile(r"</(?:td|th)\s*>", re.I)
_ANY_TAG_RE = re.compile(r"<[^<>]*>")
_SEPARATOR_RE = re.compile(r"^[-_=*~]{5,}$")


def _strip_html(s: str) -> str:
    s = _strip_comments(_strip_drop_with_content(s))
    s = _LI_OPEN_RE.sub("\n• ", s)
    s = _LI_CLOSE_RE.sub("", s)
    s = _TD_CLOSE_RE.sub(" ", s)
    s = _NEWLINE_TAG_RE.sub("\n", s)
    return _ANY_TAG_RE.sub("", s)


def html_to_plain_text(raw, max_len: int | None = None) -> str:
    """Plain text from a description/location (plain, HTML or entity-encoded HTML)."""
    text = _cap(raw)
    if not _looks_like_html(text):
        text = _decode_entities_once(text)
    if _looks_like_html(text):
        text = _decode_entities_once(_strip_html(text))
    lines = [ln.rstrip(" \t") for ln in text.split("\n")]
    lines = [ln for ln in lines if not _SEPARATOR_RE.match(ln.strip())]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if max_len is not None and len(text) > max_len:
        text = text[: max(0, max_len - 1)] + "…"
    return text


# ----------------------------------------------------- meeting URL ----

_URL_CANDIDATE_RE = re.compile(r"https://[^\s\"'<>]+", re.I)
_BOUNDARY_RE = re.compile(r"[\s\"'<>]")
_TRAILING = ")]}>.,;\"'"
_WEBEX_EXCLUDED = {"help.webex.com", "www.webex.com"}


def _is_meeting_url(u) -> bool:
    host = (u.hostname or "").lower()
    path = u.path
    if host == "teams.microsoft.com" and (path.startswith("/l/meetup-join") or path.startswith("/meet/")):
        return True
    if host == "teams.live.com" and path.startswith("/meet/"):
        return True
    if (host == "zoom.us" or host.endswith(".zoom.us")) and (path.startswith("/j/") or path.startswith("/my/")):
        return True
    if host == "meet.google.com" and len(path) > 1:
        return True
    if (host == "webex.com" or host.endswith(".webex.com")) and host not in _WEBEX_EXCLUDED:
        if re.search(r"/(meet|join)/", path, re.I) or "/j.php" in path.lower():
            return True
    if (host == "whereby.com" or host.endswith(".whereby.com")) and len(path) > 1:
        return True
    if host == "meet.jit.si" and len(path) > 1:
        return True
    return False


def _clean_candidate(raw: str) -> str:
    decoded = _decode_entities_once(raw)
    m = _BOUNDARY_RE.search(decoded)
    if m:
        decoded = decoded[: m.start()]
    return decoded.rstrip(_TRAILING)


def find_meeting_url(location, description) -> str | None:
    """First https meeting-provider URL, searching location before description."""
    cands = _URL_CANDIDATE_RE.findall(_cap(location)) + _URL_CANDIDATE_RE.findall(_cap(description))
    for raw in cands:
        c = _clean_candidate(raw)
        try:
            u = urlsplit(c)
            u.port  # noqa: B018 - validates the port
        except ValueError:
            continue
        if u.scheme == "https" and _is_meeting_url(u):
            return c
    return None


def error_message(resp) -> str:
    """Short text for an HTTP error response from an API."""
    detail = ""
    try:
        data = resp.json()
        err = data.get("error")
        if isinstance(err, dict):
            detail = err.get("message") or err.get("code") or ""
        elif isinstance(err, str):
            desc = data.get("error_description")
            detail = f"{err}: {desc}" if desc else err
    except Exception:
        detail = (resp.text or "")[:200]
    return f"{resp.status_code}: {detail}".rstrip(": ")


# --- repeating series (RRULE values as in RFC 5545, without the "RRULE:" name) -----------


def _rule_parts(rule: str) -> list[tuple[str, str]]:
    return [tuple(p.split("=", 1)) for p in rule.strip().split(";") if "=" in p]


def rrule_until(rule: str, occurrence_start: str, all_day: bool) -> str:
    """`rule` ended just before the occurrence that starts at `occurrence_start` (date or UTC "…Z")."""
    if all_day:
        until = (date.fromisoformat(occurrence_start) - timedelta(days=1)).strftime("%Y%m%d")
    else:
        until = (parse_rfc3339(occurrence_start) - timedelta(seconds=1)).strftime("%Y%m%dT%H%M%SZ")
    parts = [(k, v) for k, v in _rule_parts(rule) if k.upper() not in ("UNTIL", "COUNT")]
    return ";".join(f"{k}={v}" for k, v in [*parts, ("UNTIL", until)])


def rrule_without_count(rule: str) -> str:
    """`rule` for a series split off a longer one: a COUNT no longer fits, so it is dropped (UNTIL is kept)."""
    return ";".join(f"{k}={v}" for k, v in _rule_parts(rule) if k.upper() != "COUNT")


def time_span(a: str, b: str, all_day: bool) -> int:
    """b - a for stored starts/ends: days for dates, seconds for UTC "…Z" times."""
    if all_day:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    return int((parse_rfc3339(b) - parse_rfc3339(a)).total_seconds())


def time_shift(value: str, delta: int, all_day: bool) -> str:
    """A stored start/end moved by `delta` (days for dates, seconds for UTC "…Z" times)."""
    if all_day:
        return (date.fromisoformat(value) + timedelta(days=delta)).isoformat()
    return fmt_utc(parse_rfc3339(value) + timedelta(seconds=delta))
