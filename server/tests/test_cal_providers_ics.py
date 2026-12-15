from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from todo_server.cal import providers as P
from cal_async import sync

LJ = ZoneInfo("Europe/Ljubljana")

FEED = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
X-WR-CALNAME:Test feed
BEGIN:VEVENT
UID:a@test
SUMMARY:weekly 0900
DTSTART;TZID=Europe/Ljubljana:20261012T090000
DTEND;TZID=Europe/Ljubljana:20261012T100000
RRULE:FREQ=WEEKLY
END:VEVENT
BEGIN:VEVENT
UID:b@test
SUMMARY:weekly 0030
DTSTART;TZID=Europe/Ljubljana:20261012T003000
DTEND;TZID=Europe/Ljubljana:20261012T013000
RRULE:FREQ=WEEKLY
EXDATE;TZID=Europe/Ljubljana:20261026T003000
END:VEVENT
BEGIN:VEVENT
UID:c@test
SUMMARY:allday weekly
DTSTART;VALUE=DATE:20261011
DTEND;VALUE=DATE:20261012
RRULE:FREQ=WEEKLY
EXDATE;VALUE=DATE:20261101
END:VEVENT
BEGIN:VEVENT
UID:c@test
SUMMARY:allday moved
RECURRENCE-ID;VALUE=DATE:20261018
DTSTART;VALUE=DATE:20261020
DTEND;VALUE=DATE:20261021
END:VEVENT
BEGIN:VEVENT
UID:d@test
SUMMARY:three days over DST
DTSTART;VALUE=DATE:20261024
DTEND;VALUE=DATE:20261027
LOCATION:Room 1
DESCRIPTION:<p>Hi</p>Join https://meet.jit.si/abc
URL:https://example.com/e
END:VEVENT
BEGIN:VEVENT
UID:e@test
SUMMARY:one-off
DTSTART:20261020T080000Z
DTEND:20261020T090000Z
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n")

START = datetime(2026, 10, 5, tzinfo=timezone.utc)
END = datetime(2026, 11, 7, tzinfo=timezone.utc)


def client(handler=None):
    seen = []

    def h(req):
        seen.append(str(req.url))
        return httpx.Response(200, content=FEED.encode())

    return httpx.AsyncClient(transport=httpx.MockTransport(handler or h)), seen


def local(z: str) -> str:
    dt = datetime.strptime(z, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return dt.astimezone(LJ).strftime("%Y-%m-%d %H:%M")


async def get():
    c, _ = client()
    async with c:
        return await P.fetch("ics", {"url": "https://x/f.ics"}, "feed", START, END, c)


def by(events, title):
    return [e for e in events if e["title"] == title]


@sync
async def test_discover_and_webcal():
    c, seen = client()
    async with c:
        r = await P.discover("ics", {"url": "webcal://x/f.ics"}, c)
    assert r == [{"remote_id": "feed", "name": "Test feed", "color": None}]
    assert seen == ["https://x/f.ics"]


@sync
async def test_weekly_keeps_wall_clock_across_dst():
    starts = [local(e["start"]) for e in by(await get(), "weekly 0900")]
    assert "2026-10-19 09:00" in starts and "2026-10-26 09:00" in starts
    ev = by(await get(), "weekly 0900")[0]
    assert ev["tz"] == "Europe/Ljubljana" and ev["series_id"] == "a@test"
    assert ev["ext_id"] == "a@test@" + ev["start"] and ev["occurrence_start"] == ev["start"]


@sync
async def test_exdate_between_midnight_and_one():
    starts = [local(e["start"]) for e in by(await get(), "weekly 0030")]
    assert "2026-10-19 00:30" in starts and "2026-10-26 00:30" not in starts


@sync
async def test_all_day_exdate_override_and_25h_day():
    ev = await get()
    assert [(e["start"], e["end"]) for e in by(ev, "allday weekly")] == [
        ("2026-10-11", "2026-10-12"), ("2026-10-25", "2026-10-26")]
    moved = by(ev, "allday moved")
    assert [(e["start"], e["end"]) for e in moved] == [("2026-10-20", "2026-10-21")]
    assert moved[0]["occurrence_start"] == "2026-10-18"
    assert moved[0]["all_day"] is True


@sync
async def test_multi_day_all_day_over_dst_and_fields():
    (e,) = by(await get(), "three days over DST")
    assert (e["start"], e["end"]) == ("2026-10-24", "2026-10-27")
    assert e["series_id"] is None and e["ext_id"] == "d@test"
    assert e["location"] == "Room 1" and e["notes"].startswith("Hi")
    assert e["meeting_url"] == "https://meet.jit.si/abc" and e["url"] == "https://example.com/e"


@sync
async def test_timed_one_off_utc_format():
    (e,) = by(await get(), "one-off")
    assert (e["start"], e["end"]) == ("2026-10-20T08:00:00Z", "2026-10-20T09:00:00Z")
    assert e["all_day"] is False


@sync
async def test_window_excludes_outside():
    c, _ = client()
    async with c:
        r = await P.fetch("ics", {"url": "https://x"}, "feed",
                          datetime(2027, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 8, tzinfo=timezone.utc), c)
    assert by(r, "one-off") == []


@sync
async def test_http_error_is_provider_error():
    c, _ = client(lambda r: httpx.Response(404))
    async with c:
        with pytest.raises(P.ProviderError):
            await P.discover("ics", {"url": "https://x"}, c)


@sync
async def test_ensure_fresh_noop_for_ics():
    c, _ = client()
    creds = {"url": "u"}
    assert await P.ensure_fresh("ics", creds, {}, c) == (creds, False)


# ---- hostile feeds: bounded time, the rest of the feed survives ----

def _feed(*events):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\n" + "".join(events) + "END:VCALENDAR\r\n")


def _ev(uid, rule="", extra="", start="20200101T000000Z"):
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nSUMMARY:{uid}\r\nDTSTART:{start}\r\nDTEND:{start}\r\n"
            f"{rule}{extra}END:VEVENT\r\n")


async def _fetch(text):
    c = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=text.encode())))
    async with c:
        return await P.fetch("ics", {"url": "https://x/f.ics"}, "feed", START, END, c)


@sync
async def test_secondly_rule_is_dropped_and_rest_of_feed_kept():
    import time

    t = time.monotonic()
    ev = await _fetch(_feed(
        _ev("bad", "RRULE:FREQ=SECONDLY\r\n"),
        _ev("bad2", "RRULE:FREQ=DAILY;BYHOUR=0,1,2,3,4,5,6,7,8,9,10,11,12;BYMINUTE=0,10,20,30,40,50;BYSECOND=0,30\r\n"),
        _ev("count", "RRULE:FREQ=MINUTELY;COUNT=999999999;INTERVAL=1\r\n"),
        _ev("ok", "RRULE:FREQ=WEEKLY\r\n", start="20261012T090000Z"),
    ))
    assert time.monotonic() - t < 15
    assert len([e for e in ev if e["title"] == "ok"]) >= 4
    assert not [e for e in ev if e["title"] in ("bad", "bad2", "count")]  # outside the window: shown once at most


@sync
async def test_huge_rdate_list_and_old_daily_start_stay_bounded():
    rdates = "RDATE:" + ",".join(f"{2026}{m:02d}{d:02d}T000000Z" for m in (10, 11) for d in range(1, 29)) + "\r\n"
    feed = _feed(_ev("rd", rdates, start="20261001T000000Z"), _ev("old", "RRULE:FREQ=DAILY;COUNT=999999999\r\n", start="00010101T000000Z"),
                 _ev("ok", "RRULE:FREQ=WEEKLY\r\n", start="20261012T090000Z"))
    ev = await _fetch(feed)
    assert [e for e in ev if e["title"] == "ok"]


@sync
async def test_oversize_download_is_refused(monkeypatch):
    from todo_server.cal.providers import ics

    monkeypatch.setattr(ics, "MAX_FEED_BYTES", 1000)
    with pytest.raises(P.ProviderError, match="bigger"):
        await _fetch(_feed(_ev("a", extra="DESCRIPTION:" + "x" * 5000 + "\r\n")))
