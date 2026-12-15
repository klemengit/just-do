import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from cal_async import sync
from todo_server.cal import providers as P
from todo_server.cal.providers import google, outlook

S, E = datetime(2026, 10, 1, tzinfo=timezone.utc), datetime(2026, 11, 1, tzinfo=timezone.utc)
CFG = {"client_id": "cid", "client_secret": "sec", "tenant": "common"}


def mk(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def js(data, status=200):
    return httpx.Response(status, json=data)


def test_auth_urls():
    q = parse_qs(urlparse(google.auth_url("st", "https://a/cb", CFG)).query)
    assert q["state"] == ["st"] and q["access_type"] == ["offline"]
    assert "https://www.googleapis.com/auth/calendar" in q["scope"][0].split()
    u = urlparse(outlook.auth_url("st", "https://a/cb", {**CFG, "tenant": "T"}))
    assert u.path == "/T/oauth2/v2.0/authorize"
    assert parse_qs(u.query)["scope"][0] == "openid profile offline_access User.Read Calendars.ReadWrite"


@sync
async def test_google_exchange_and_refresh():
    def h(req):
        if req.url.path == "/token":
            f = parse_qs(req.content.decode())
            if f["grant_type"] == ["authorization_code"]:
                return js({"access_token": "A", "refresh_token": "R", "expires_in": 3600})
            if f["refresh_token"] == ["bad"]:
                return js({"error": "invalid_grant"}, 400)
            return js({"access_token": "A2", "expires_in": 3600})
        return js({"email": "me@x.com", "name": "Me"})
    async with mk(h) as c:
        creds = await google.exchange("code", "https://a/cb", CFG, c)
        assert creds["email"] == "me@x.com" and creds["refresh_token"] == "R"
        assert creds["expires_at"] > time.time() * 1000
        assert await P.ensure_fresh("google", creds, CFG, c) == (creds, False)
        old = {**creds, "expires_at": int(time.time() * 1000) + 10_000}
        new, changed = await P.ensure_fresh("google", old, CFG, c)
        assert changed and new["access_token"] == "A2" and new["refresh_token"] == "R"
        with pytest.raises(P.ReauthRequired):
            await P.ensure_fresh("google", {**old, "refresh_token": "bad"}, CFG, c)


@sync
async def test_outlook_exchange_and_refresh():
    def h(req):
        if req.url.path.endswith("/token"):
            f = parse_qs(req.content.decode())
            if f["grant_type"] == ["authorization_code"]:
                return js({"access_token": "A", "refresh_token": "R", "expires_in": 3600})
            return js({"access_token": "A2", "refresh_token": "R2", "expires_in": 3600})
        return js({"mail": None, "userPrincipalName": "u@corp.com", "displayName": "U"})
    async with mk(h) as c:
        creds = await outlook.exchange("code", "https://a/cb", CFG, c)
        assert creds["email"] == "u@corp.com"
        new, ch = await P.ensure_fresh("outlook", {**creds, "expires_at": 0}, CFG, c)
        assert ch and new["refresh_token"] == "R2"


GC = {"access_token": "T"}


@sync
async def test_google_discover_paginates():
    def h(req):
        assert req.headers["Authorization"] == "Bearer T"
        if "pageToken" not in req.url.params:
            return js({"items": [{"id": "a@x", "summary": "A", "backgroundColor": "#16a765",
                                    "accessRole": "owner"}], "nextPageToken": "n"})
        return js({"items": [{"id": "b", "summary": "B", "summaryOverride": "Bee"}]})
    async with mk(h) as c:
        r = await P.discover("google", GC, c)
    assert r == [{"remote_id": "a@x", "name": "A", "color": "#16a765", "writable": True},
                 {"remote_id": "b", "name": "Bee", "color": None, "writable": False}]


@sync
async def test_google_fetch_single_events():
    pages = []

    def h(req):
        p = req.url.params
        pages.append(dict(p))
        assert req.url.raw_path.startswith(b"/calendar/v3/calendars/a%40x/events")
        assert p["singleEvents"] == "true" and p["timeMin"] == "2026-10-01T00:00:00Z"
        if "pageToken" not in p:
            return js({"items": [
                {"id": "e1_20261005T070000Z", "summary": "Stand-up", "recurringEventId": "e1",
                 "originalStartTime": {"dateTime": "2026-10-05T09:00:00+02:00"},
                 "start": {"dateTime": "2026-10-05T09:00:00+02:00", "timeZone": "Europe/Ljubljana"},
                 "end": {"dateTime": "2026-10-05T09:30:00+02:00"}, "htmlLink": "https://g/e",
                 "hangoutLink": "https://meet.google.com/abc-defg-hij",
                 "description": "<b>Agenda</b><br>one",
                 "attendees": [{"email": "a@x", "responseStatus": "accepted", "displayName": "A"},
                               {"email": "room@x", "resource": True}]},
                {"id": "gone", "status": "cancelled", "start": {"date": "2026-10-06"}, "end": {"date": "2026-10-07"}},
            ], "nextPageToken": "n"})
        return js({"items": [{"id": "d1", "summary": "Holiday", "start": {"date": "2026-10-25"},
                              "end": {"date": "2026-10-26"}}]})
    async with mk(h) as c:
        r = await P.fetch("google", GC, "a@x", S, E, c)
    assert len(pages) == 2 and len(r) == 2
    a, b = r
    assert (a["start"], a["end"], a["tz"]) == ("2026-10-05T07:00:00Z", "2026-10-05T07:30:00Z", "Europe/Ljubljana")
    assert a["series_id"] == "e1" and a["occurrence_start"] == "2026-10-05T07:00:00Z"
    assert a["notes"] == "Agenda\none" and a["meeting_url"] == "https://meet.google.com/abc-defg-hij"
    assert a["attendees"] == [{"email": "a@x", "name": "A", "status": "accepted"}]
    assert (b["all_day"], b["start"], b["end"], b["series_id"]) == (True, "2026-10-25", "2026-10-26", None)


@sync
async def test_google_401_is_reauth():
    async with mk(lambda r: js({"error": {"message": "x"}}, 401)) as c:
        with pytest.raises(P.ReauthRequired):
            await P.fetch("google", GC, "primary", S, E, c)


@sync
async def test_google_other_error_message():
    async with mk(lambda r: js({"error": {"message": "Rate limit"}}, 403)) as c:
        with pytest.raises(P.ProviderError, match="Rate limit"):
            await P.discover("google", GC, c)


@sync
async def test_outlook_discover_and_fetch_utc_with_paging():
    def h(req):
        if req.url.path == "/v1.0/me/calendars":
            return js({"value": [{"id": "AA=", "name": "Cal", "hexColor": "#0078d4"},
                                 {"id": "BB", "name": "Other", "hexColor": ""}]})
        assert 'outlook.timezone="UTC"' in req.headers["Prefer"]
        if "page2" not in str(req.url):
            assert req.url.raw_path.startswith(b"/v1.0/me/calendars/AA%3D/calendarView")
            return js({"value": [
                {"id": "o1", "subject": "Sync", "isAllDay": False, "seriesMasterId": "m1",
                 "start": {"dateTime": "2026-10-05T09:00:00.0000000", "timeZone": "UTC"},
                 "end": {"dateTime": "2026-10-05T09:30:00.0000000", "timeZone": "UTC"},
                 "location": {"displayName": "Room"}, "webLink": "https://o/e",
                 "body": {"contentType": "text", "content": "Join https://teams.microsoft.com/l/meetup-join/x"},
                 "attendees": [{"type": "required", "status": {"response": "tentativelyAccepted"},
                                "emailAddress": {"address": "a@x", "name": "A"}}]},
                {"id": "x", "subject": "cancelled", "isCancelled": True, "isAllDay": False,
                 "start": {"dateTime": "2026-10-05T09:00:00.0000000"}, "end": {"dateTime": "2026-10-05T10:00:00.0000000"}},
            ], "@odata.nextLink": "https://graph.microsoft.com/v1.0/page2"})
        return js({"value": [{"id": "o2", "subject": "", "isAllDay": True,
                              "start": {"dateTime": "2026-10-24T00:00:00.0000000"},
                              "end": {"dateTime": "2026-10-25T00:00:00.0000000"}}]})
    async with mk(h) as c:
        cals = await P.discover("outlook", GC, c)
        assert cals == [{"remote_id": "AA=", "name": "Cal", "color": "#0078d4"},
                        {"remote_id": "BB", "name": "Other", "color": None}]
        r = await P.fetch("outlook", GC, "AA=", S, E, c)
    a, b = r
    assert (a["start"], a["end"], a["location"]) == ("2026-10-05T09:00:00Z", "2026-10-05T09:30:00Z", "Room")
    assert a["series_id"] == "m1" and a["meeting_url"] == "https://teams.microsoft.com/l/meetup-join/x"
    assert a["attendees"] == [{"email": "a@x", "name": "A", "status": "tentative"}]
    assert (b["all_day"], b["start"], b["end"], b["title"]) == (True, "2026-10-24", "2026-10-25", "(no title)")
