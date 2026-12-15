"""ICS feed and shared iCalendar parsing/expansion."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

import httpx
import icalendar
import recurring_ical_events

from .common import (
    ProviderError, find_meeting_url, fmt_date, fmt_utc, html_to_plain_text, limited_request, to_utc,
)


log = logging.getLogger("todo.cal")


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url.lower().startswith("webcal://"):
        return "https://" + url[len("webcal://"):]
    if url.lower().startswith("webcals://"):
        return "https://" + url[len("webcals://"):]
    return url


def _text(v) -> str:
    return str(v).strip() if v is not None else ""


def _zone_name(dt) -> str | None:
    tz = getattr(dt, "tzinfo", None)
    if tz is None:
        return None
    key = getattr(tz, "key", None)
    if key:
        return key
    name = tz.tzname(dt)
    return "UTC" if name in ("UTC", "Z") else None


def _is_date(v) -> bool:
    return isinstance(v, date) and not isinstance(v, datetime)


def _dtvalue(comp, name):
    prop = comp.get(name)
    return getattr(prop, "dt", None)


def _scan_recurring(cal) -> set[str]:
    """UIDs that are part of a repeating series (rule, RDATE or override)."""
    out: set[str] = set()
    for c in cal.walk("VEVENT"):
        if "RRULE" in c or "RDATE" in c or "RECURRENCE-ID" in c:
            out.add(_text(c.get("UID")))
    return out


def _attendees(comp) -> list[dict] | None:
    raw = comp.get("ATTENDEE")
    if raw is None:
        return None
    items = raw if isinstance(raw, list) else [raw]
    out = []
    for a in items:
        email = str(a)
        if email.lower().startswith("mailto:"):
            email = email[7:]
        params = getattr(a, "params", {})
        status = str(params.get("PARTSTAT", "NEEDS-ACTION")).lower().replace("-", "")
        out.append({"email": email, "name": str(params.get("CN", "")), "status": status})
    return out or None


# ---------------------------------------------------------------- limits ----

MAX_FEED_BYTES = 10 * 1024 * 1024  # decompressed bytes of one feed download
MAX_DOWNLOAD_SEC = 30.0  # total time for one download, however slowly it trickles
MAX_RDATES = 500  # RDATE values kept per event
MAX_OCC_PER_EVENT = 2000
MAX_OCC_PER_FEED = 20000
MAX_TIME_PRODUCT = 24  # BYHOUR x BYMINUTE x BYSECOND values of a repeat rule
EVENT_SEC = 3.0  # time for expanding one event in the worker
WORKER_SEC = 25.0  # total time of the worker; the parent kills it a little later


class _Slow(Exception):
    """One step took longer than its limit."""


def _first(rule, key):
    v = rule.get(key)
    return v[0] if v else None


def _rule_ok(rule) -> bool:
    """False for a repeat rule that is more frequent than daily or fans out into many times a day."""
    if str(_first(rule, "FREQ")).upper() not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return False
    n = 1
    for key in ("BYHOUR", "BYMINUTE", "BYSECOND"):
        n *= max(1, len(rule.get(key) or []))
    return n <= MAX_TIME_PRODUCT


def _sanitize(comp) -> bool:
    """Drop what could expand without bound. True if something was dropped."""
    dropped = False
    rr = comp.get("RRULE")
    if rr is not None:
        rules = rr if isinstance(rr, list) else [rr]
        good = [r for r in rules if _rule_ok(r)]
        if len(good) != len(rules):
            dropped = True
            comp.pop("RRULE")
            for r in good:
                comp.add("RRULE", r)
    rd = comp.get("RDATE")
    if rd is not None:
        items = rd if isinstance(rd, list) else [rd]
        left = MAX_RDATES
        for it in items:
            if len(it.dts) > left:
                it.dts = it.dts[:left]
                dropped = True
            left -= len(it.dts)
    return dropped


def _occurrence(comp, recurring: set[str]) -> dict | None:
    s = _dtvalue(comp, "DTSTART")
    if s is None:
        return None
    uid = _text(comp.get("UID"))
    all_day = _is_date(s)
    e = comp.end
    tz = None
    if all_day:
        if not _is_date(e) or e <= s:
            e = s + timedelta(days=1)
        start_s, end_s = fmt_date(s), fmt_date(e)
    else:
        if _is_date(e):
            e = datetime(e.year, e.month, e.day)
        if to_utc(e) < to_utc(s):
            e = s
        tz = _zone_name(s)
        start_s, end_s = fmt_utc(s), fmt_utc(e)
    series_id = occ_start = None
    ext_id = uid
    if uid in recurring:
        rid = _dtvalue(comp, "RECURRENCE-ID")
        orig = rid if rid is not None else s
        if _is_date(orig):
            occ_start = fmt_date(orig)
        else:
            occ_start = fmt_utc(orig)
        series_id = uid
        ext_id = f"{uid}@{occ_start}"
    location = _text(comp.get("LOCATION"))
    desc = _text(comp.get("DESCRIPTION"))
    url = comp.get("URL")
    return {
        "ext_id": ext_id,
        "title": _text(comp.get("SUMMARY")) or "(no title)",
        "all_day": all_day,
        "start": start_s,
        "end": end_s,
        "tz": tz,
        "location": html_to_plain_text(location),
        "notes": html_to_plain_text(desc, max_len=4000),
        "url": str(url) if url else None,
        "meeting_url": find_meeting_url(location, desc),
        "attendees": _attendees(comp),
        "series_id": series_id,
        "occurrence_start": occ_start,
    }


def _limit(seconds: float):
    """Context manager: raise _Slow in the main thread after `seconds` (worker process only)."""
    import contextlib
    import signal

    @contextlib.contextmanager
    def cm():
        def fire(signum, frame):
            raise _Slow()

        old = signal.signal(signal.SIGALRM, fire)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)

    return cm()


def expand_calendar(cal: icalendar.Calendar, start: datetime, end: datetime, *,
                    event_sec: float | None = None, total_sec: float | None = None) -> list[dict]:
    """Occurrences of all VEVENTs overlapping [start, end).

    Repeats are expanded in the event's own zone (so wall-clock times hold across
    DST), with EXDATE and RECURRENCE-ID overrides applied. All-day dates are
    never converted through UTC, and their span is counted in calendar days.

    Repeat rules more frequent than daily are dropped (the event shows once),
    RDATE lists are cut, and each repeating event is expanded on its own, so one
    broken or slow event only loses itself. With `event_sec` (worker process
    only: it uses an alarm signal) each event also has a time limit; with
    `total_sec` the whole feed has one and `_Slow` is raised when it runs out.
    """
    start, end = to_utc(start), to_utc(end)
    recurring = _scan_recurring(cal)
    zones = list(cal.walk("VTIMEZONE"))
    singles: list = []
    groups: dict[str, list] = {}
    for c in cal.walk("VEVENT"):
        if "RRULE" in c or "RDATE" in c or "RECURRENCE-ID" in c:
            groups.setdefault(_text(c.get("UID")), []).append(c)
        else:
            singles.append(c)
    batches = ([singles] if singles else []) + list(groups.values())
    t_end = time.monotonic() + total_sec if total_sec else None
    out: list[dict] = []
    for batch in batches:
        if t_end is not None and time.monotonic() > t_end:
            raise _Slow()
        sub = icalendar.Calendar()
        for z in zones:
            sub.add_component(z)
        for c in batch:
            if _sanitize(c):
                log.warning("calendar feed: unbounded repeat dropped in %r", _text(c.get("UID")))
            sub.add_component(c)
        try:
            if event_sec:
                with _limit(event_sec):
                    occurrences = recurring_ical_events.of(sub).between(start, end)
                    items = [_occurrence(comp, recurring) for comp in occurrences]
            else:
                occurrences = recurring_ical_events.of(sub).between(start, end)
                items = [_occurrence(comp, recurring) for comp in occurrences]
        except _Slow:
            log.warning("calendar feed: event %r skipped (too slow)", _text(batch[0].get("UID")))
            continue
        except Exception:  # noqa: BLE001 - one bad event must not lose the feed
            log.warning("calendar feed: event %r skipped (unreadable)", _text(batch[0].get("UID")))
            continue
        items = [i for i in items if i is not None]
        if len(items) > MAX_OCC_PER_EVENT and batch is not singles:
            items = items[:MAX_OCC_PER_EVENT]
        out.extend(items)
        if len(out) > MAX_OCC_PER_FEED:
            break
    out.sort(key=lambda o: o["start"])
    return out[:MAX_OCC_PER_FEED]


def parse_ics(data: bytes | str) -> icalendar.Calendar:
    try:
        return icalendar.Calendar.from_ical(data)
    except Exception as exc:  # malformed feed
        raise ProviderError(f"Could not read the calendar data: {exc}") from exc


# ------------------------------------------------- worker process (hard limit) ----

async def run_worker(request: dict, wall_sec: float = WORKER_SEC + 5) -> dict:
    """Parse and expand in a child process, so a hostile feed can freeze neither the event loop
    nor the GIL, and can be killed at the time limit. Returns the worker's answer."""
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "LANG", "TZ") if k in os.environ}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "todo_server.cal.providers.ics_worker",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps(request).encode()), wall_sec)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise ProviderError("The calendar is too large or too complex to read") from None
    except BaseException:
        proc.kill()
        raise
    try:
        res = json.loads(out)
    except ValueError:
        raise ProviderError("The calendar is too large or too complex to read") from None
    if "error" in res:
        raise ProviderError(res["error"])
    return res


def _pack(parts) -> list[str]:
    return [base64.b64encode(p if isinstance(p, bytes) else p.encode()).decode() for p in parts]


async def expand_parts(parts, start: datetime, end: datetime, strict: bool) -> dict:
    """Expand iCalendar texts (merged into one calendar) off the event loop, with hard limits.

    Returns {"events": [...], "uids": [[UID of each VEVENT of part 0], ...]}.
    """
    return await run_worker({
        "op": "expand", "parts": _pack(parts), "strict": strict,
        "start": to_utc(start).isoformat(), "end": to_utc(end).isoformat(),
    })


async def feed_name(data: bytes) -> str | None:
    res = await run_worker({"op": "name", "parts": _pack([data])})
    return res["name"]


async def discover(creds: dict, client: httpx.AsyncClient) -> list[dict]:
    url = normalize_url(creds.get("url", ""))
    if not url.lower().startswith(("http://", "https://")):
        raise ProviderError("The calendar address must start with https:// or webcal://")
    data = await _load(url, client)
    name = await feed_name(data)
    return [{"remote_id": "feed", "name": name or "Calendar", "color": None}]


async def _load(url: str, client: httpx.AsyncClient) -> bytes:
    resp = await limited_request(client, "GET", url, max_bytes=MAX_FEED_BYTES, deadline=MAX_DOWNLOAD_SEC,
                                 what="the calendar feed")
    if resp.status_code != 200:
        raise ProviderError(f"Calendar feed returned {resp.status_code}")
    return resp.content


async def fetch(creds: dict, remote_id: str, start: datetime, end: datetime,
                client: httpx.AsyncClient) -> list[dict]:
    data = await _load(normalize_url(creds.get("url", "")), client)
    return (await expand_parts([data], start, end, strict=True))["events"]
