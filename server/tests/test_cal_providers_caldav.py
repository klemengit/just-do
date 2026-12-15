from datetime import datetime, timezone

import httpx
import pytest

from cal_async import sync
from todo_server.cal import providers as P

CREDS = {"server": "https://dav.example.com", "username": "u", "password": "p"}
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:i="http://apple.com/ns/ical/"'


def ms(*responses):
    return f'<?xml version="1.0"?><d:multistatus {NS}>{"".join(responses)}</d:multistatus>'


def resp(href, prop):
    return f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{prop}</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"


def xml(body, status=207):
    return httpx.Response(status, content=body.encode(), headers={"content-type": "application/xml"})


LIST = ms(
    resp("/cal/home/", "<d:resourcetype><d:collection/></d:resourcetype>"),
    resp("/cal/home/work/", "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype><d:displayname>Work</d:displayname>"
         "<i:calendar-color>#FF8800FF</i:calendar-color>"
         '<c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set>'),
    resp("/cal/home/tasks/", "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype><d:displayname>Tasks</d:displayname>"
         '<c:supported-calendar-component-set><c:comp name="VTODO"/></c:supported-calendar-component-set>'),
    resp("/cal/home/plain/", "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype><i:calendar-color>red</i:calendar-color>"),
)


def server(log, principal_at="/"):
    def h(req):
        log.append((req.method, req.url.path, req.headers.get("Depth")))
        assert req.headers["Authorization"].startswith("Basic ")
        body = req.content.decode()
        if "current-user-principal" in body:
            if req.url.path == principal_at:
                return xml(ms(resp(req.url.path, "<d:current-user-principal><d:href>/principals/u/</d:href></d:current-user-principal>")))
            return httpx.Response(404)
        if "calendar-home-set" in body:
            assert req.url.path == "/principals/u/"
            return xml(ms(resp("/principals/u/", "<c:calendar-home-set><d:href>/cal/home/</d:href></c:calendar-home-set>")))
        if "resourcetype" in body:
            assert req.url.path == "/cal/home/" and req.headers["Depth"] == "1"
            return xml(LIST)
        if req.method == "REPORT":
            return report(req)
        return httpx.Response(500)
    return h


ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:r1
DTSTART;TZID=Europe/Ljubljana:20261012T090000
DTEND;TZID=Europe/Ljubljana:20261012T100000
RRULE:FREQ=WEEKLY
EXDATE;TZID=Europe/Ljubljana:20261026T090000
SUMMARY:Weekly
END:VEVENT
BEGIN:VEVENT
UID:r1
RECURRENCE-ID;TZID=Europe/Ljubljana:20261019T090000
DTSTART;TZID=Europe/Ljubljana:20261019T110000
DTEND;TZID=Europe/Ljubljana:20261019T120000
SUMMARY:Weekly moved
END:VEVENT
END:VCALENDAR""".replace("\n", "\r\n")

ONE = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:solo
DTSTART;VALUE=DATE:20261024
DTEND;VALUE=DATE:20261026
SUMMARY:Trip
END:VEVENT
END:VCALENDAR""".replace("\n", "\r\n")


def report(req):
    body = req.content.decode()
    assert 'time-range start="20261005T000000Z" end="20261107T000000Z"' in body
    return xml(ms(resp("/cal/home/work/r1.ics", f"<c:calendar-data><![CDATA[{ICS}]]></c:calendar-data>"),
                  resp("/cal/home/work/solo.ics", f"<c:calendar-data><![CDATA[{ONE}]]></c:calendar-data>")))


@sync
async def test_discover_filters_and_colors():
    log = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(server(log))) as c:
        r = await P.discover("caldav", CREDS, c)
    assert r == [
        {"remote_id": "https://dav.example.com/cal/home/work/", "name": "Work", "color": "#FF8800",
         "writable": True},
        {"remote_id": "https://dav.example.com/cal/home/plain/", "name": "plain", "color": None, "writable": True},
    ]
    assert log[0] == ("PROPFIND", "/", "0")


@sync
async def test_discover_falls_back_to_well_known():
    log = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(server(log, "/.well-known/caldav"))) as c:
        r = await P.discover("caldav", CREDS, c)
    assert len(r) == 2
    assert [p for _, p, _ in log[:2]] == ["/", "/.well-known/caldav"]


@sync
async def test_discover_failure_is_provider_error():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401))) as c:
        with pytest.raises(P.ProviderError):
            await P.discover("caldav", CREDS, c)


@sync
async def test_fetch_expands_series_with_exdate_and_override():
    log = []
    s, e = datetime(2026, 10, 5, tzinfo=timezone.utc), datetime(2026, 11, 7, tzinfo=timezone.utc)
    async with httpx.AsyncClient(transport=httpx.MockTransport(server(log))) as c:
        r = await P.fetch("caldav", CREDS, "https://dav.example.com/cal/home/work/", s, e, c)
    weekly = sorted((x for x in r if x["series_id"] == "r1"), key=lambda x: x["start"])
    # 12 Oct 07:00Z (CEST), 19 Oct moved to 11:00 local = 09:00Z, 26 Oct excluded, 2 Nov 08:00Z (CET)
    assert [x["start"] for x in weekly] == ["2026-10-12T07:00:00Z", "2026-10-19T09:00:00Z", "2026-11-02T08:00:00Z"]
    assert weekly[1]["title"] == "Weekly moved"
    assert weekly[1]["occurrence_start"] == "2026-10-19T07:00:00Z"
    assert weekly[1]["ext_id"] == "r1@2026-10-19T07:00:00Z"
    (trip,) = [x for x in r if x["title"] == "Trip"]
    assert (trip["start"], trip["end"], trip["all_day"], trip["ext_id"]) == ("2026-10-24", "2026-10-26", True, "solo")
    assert log[-1][0] == "REPORT" and log[-1][2] == "1"


@sync
async def test_fetch_404_is_empty_and_500_is_error():
    s, e = datetime(2026, 10, 5, tzinfo=timezone.utc), datetime(2026, 11, 7, tzinfo=timezone.utc)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as c:
        assert await P.fetch("caldav", CREDS, "https://dav.example.com/x/", s, e, c) == []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as c:
        with pytest.raises(P.ProviderError):
            await P.fetch("caldav", CREDS, "https://dav.example.com/x/", s, e, c)
