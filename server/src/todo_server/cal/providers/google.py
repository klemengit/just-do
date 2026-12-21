"""Google Calendar (OAuth, REST v3): read, and write events of owner/writer calendars."""

from __future__ import annotations

import time
from datetime import datetime
from urllib.parse import quote, urlencode

import httpx

from .common import (
    Conflict, ProviderError, ReauthRequired, Transient, WriteDenied, error_message, find_meeting_url,
    fmt_utc, html_to_plain_text, parse_rfc3339, rrule_until, rrule_without_count, time_shift, time_span, to_utc,
    write_error,
)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/calendar/v3"
USERINFO = "https://www.googleapis.com/oauth2/v3/userinfo"
TOKENINFO = "https://oauth2.googleapis.com/tokeninfo"
SCOPES = ["openid", "email", "profile", "https://www.googleapis.com/auth/calendar"]
# Either scope allows writing events; `calendar.readonly` (older grants) does not.
WRITE_SCOPES = {"https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/calendar.events"}


def can_write(creds: dict) -> bool:
    """False when the grant is known to lack a write scope (unknown scope counts as writable)."""
    if creds.get("no_write"):
        return False
    scope = creds.get("scope")
    if scope is None:
        return True
    return bool(WRITE_SCOPES & set(scope.split()))


async def load_scope(creds: dict, client: httpx.AsyncClient) -> str | None:
    """The scopes of the current access token (tokeninfo), or None when Google does not say."""
    try:
        resp = await client.get(TOKENINFO, params={"access_token": creds.get("access_token", "")})
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    try:
        return resp.json().get("scope")
    except ValueError:
        return None


def auth_url(state: str, redirect_uri: str, cfg: dict) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })


async def _token(client, data: dict) -> dict:
    try:
        resp = await client.post(TOKEN_URL, data=data)
    except httpx.HTTPError as exc:
        raise ProviderError(f"Google sign-in failed: {exc}") from exc
    if resp.status_code != 200:
        msg = error_message(resp)
        if data.get("grant_type") == "refresh_token" and "invalid_grant" in resp.text:
            raise ReauthRequired("Google access was revoked or expired. Connect the account again.")
        raise ProviderError(f"Google sign-in failed ({msg})")
    return resp.json()


async def exchange(code: str, redirect_uri: str, cfg: dict, client: httpx.AsyncClient) -> dict:
    tok = await _token(client, {
        "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
        "code": code, "redirect_uri": redirect_uri, "grant_type": "authorization_code",
    })
    try:
        info = (await client.get(USERINFO, headers={"Authorization": f"Bearer {tok['access_token']}"})).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ProviderError(f"Could not read the Google profile: {exc}") from exc
    email = info.get("email")
    if not email:
        raise ProviderError("Google did not return an email address")
    if not tok.get("refresh_token"):
        raise ProviderError("Google did not grant offline access. Remove the app in your Google account and connect again.")
    return {
        "access_token": tok["access_token"],
        "refresh_token": tok["refresh_token"],
        "expires_at": int(time.time() * 1000) + int(tok.get("expires_in", 3600)) * 1000,
        "email": email,
        "name": info.get("name") or email,
        "scope": tok.get("scope"),
    }


async def ensure_fresh(creds: dict, cfg: dict, client: httpx.AsyncClient) -> tuple[dict, bool]:
    if creds.get("expires_at", 0) > time.time() * 1000 + 60_000 or not creds.get("refresh_token"):
        return creds, False
    tok = await _token(client, {
        "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
        "grant_type": "refresh_token", "refresh_token": creds["refresh_token"],
    })
    new = dict(creds)
    new["access_token"] = tok["access_token"]
    new["expires_at"] = int(time.time() * 1000) + int(tok.get("expires_in", 3600)) * 1000
    if tok.get("refresh_token"):
        new["refresh_token"] = tok["refresh_token"]
    if tok.get("scope"):
        new["scope"] = tok["scope"]
    return new, True


async def _get(client, creds, url, params):
    try:
        resp = await client.get(url, params=params,
                                headers={"Authorization": f"Bearer {creds['access_token']}"})
    except httpx.HTTPError as exc:
        raise ProviderError(f"Google request failed: {exc}") from exc
    if resp.status_code == 401:
        raise ReauthRequired("Google access was revoked or expired. Connect the account again.")
    if resp.status_code != 200:
        raise ProviderError(f"Google Calendar error ({error_message(resp)})")
    return resp.json()


async def discover(creds: dict, client: httpx.AsyncClient) -> list[dict]:
    out, token = [], None
    while True:
        params = {"maxResults": 250}
        if token:
            params["pageToken"] = token
        data = await _get(client, creds, f"{API}/users/me/calendarList", params)
        for c in data.get("items", []):
            out.append({"remote_id": c["id"], "name": c.get("summaryOverride") or c.get("summary") or c["id"],
                        "color": c.get("backgroundColor"),
                        "writable": c.get("accessRole") in ("owner", "writer")})
        token = data.get("nextPageToken")
        if not token:
            return out


def _attendees(items):
    if not items:
        return None
    return [{"email": a.get("email", ""), "name": a.get("displayName", ""),
             "status": a.get("responseStatus", "needsAction")}
            for a in items if not a.get("resource")] or None


def _meeting_url(e, location, description):
    if e.get("hangoutLink"):
        return e["hangoutLink"]
    for ep in (e.get("conferenceData") or {}).get("entryPoints", []):
        if ep.get("entryPointType") == "video" and ep.get("uri"):
            return ep["uri"]
    return find_meeting_url(location, description)


def _convert(e: dict) -> dict | None:
    if e.get("status") == "cancelled" or "start" not in e or "end" not in e:
        return None
    s, en = e["start"], e["end"]
    all_day = "date" in s
    if all_day:
        start, end = s["date"], en["date"]
    else:
        start, end = fmt_utc(parse_rfc3339(s["dateTime"])), fmt_utc(parse_rfc3339(en["dateTime"]))
    ost = e.get("originalStartTime") or {}
    occ = ost.get("date") or (fmt_utc(parse_rfc3339(ost["dateTime"])) if ost.get("dateTime") else None)
    location, desc = e.get("location", ""), e.get("description", "")
    return {
        "ext_id": e["id"],
        "title": (e.get("summary") or "").strip() or "(no title)",
        "all_day": all_day,
        "start": start,
        "end": end,
        "tz": s.get("timeZone") or en.get("timeZone"),
        "location": html_to_plain_text(location),
        "notes": html_to_plain_text(desc, max_len=4000),
        "url": e.get("htmlLink"),
        "meeting_url": _meeting_url(e, location, desc),
        "attendees": _attendees(e.get("attendees")),
        "series_id": e.get("recurringEventId"),
        "occurrence_start": occ if e.get("recurringEventId") else None,
        "remote": {"id": e["id"], "etag": e.get("etag"), "series": e.get("recurringEventId")},
    }


async def fetch(creds: dict, remote_id: str, start: datetime, end: datetime,
                client: httpx.AsyncClient) -> list[dict]:
    url = f"{API}/calendars/{quote(remote_id, safe='')}/events"
    out, token = [], None
    while True:
        params = {"timeMin": fmt_utc(to_utc(start)), "timeMax": fmt_utc(to_utc(end)),
                  "singleEvents": "true", "orderBy": "startTime", "maxResults": 250}
        if token:
            params["pageToken"] = token
        data = await _get(client, creds, url, params)
        for e in data.get("items", []):
            ev = _convert(e)
            if ev:
                out.append(ev)
        token = data.get("nextPageToken")
        if not token:
            return out


# ---------------------------------------------------------------- write ----

def _when(value: str, all_day: bool, tz: str | None) -> dict:
    if all_day:
        return {"date": value, "dateTime": None, "timeZone": None}
    return {"dateTime": value, "timeZone": tz or "UTC", "date": None}


def event_body(ev: dict) -> dict:
    """The fields we own, as a Google event (PATCH body; nulls clear the other time form)."""
    return {
        "summary": ev["title"],
        "location": ev.get("location") or "",
        "description": ev.get("notes") or "",
        "start": _when(ev["start"], ev["all_day"], ev.get("tz")),
        "end": _when(ev["end"], ev["all_day"], ev.get("tz")),
    }


def _remote_of(data: dict) -> dict:
    return {"id": data["id"], "etag": data.get("etag"), "series": data.get("recurringEventId")}


def _updated_ms(data: dict) -> int | None:
    try:
        return int(parse_rfc3339(data["updated"]).timestamp() * 1000)
    except (KeyError, ValueError, TypeError):
        return None


async def _send(client, creds, method, url, what, json=None, etag=None):
    headers = {"Authorization": f"Bearer {creds['access_token']}"}
    if etag:
        headers["If-Match"] = etag
    try:
        resp = await client.request(method, url, json=json, headers=headers)
    except httpx.HTTPError as exc:
        raise Transient(f"{what}: {exc}") from exc
    if resp.status_code == 401:
        raise ReauthRequired("Google access was revoked or expired. Connect the account again.")
    if resp.status_code == 403 and "insufficient" in resp.text.lower() and "scope" in resp.text.lower():
        raise WriteDenied("Google access does not allow editing. Reconnect the account.")
    if resp.status_code == 403 and "ratelimit" in resp.text.lower().replace(" ", ""):
        raise Transient(f"{what} ({error_message(resp)})")
    return resp


def _ev_url(cal_remote: str, event_id: str = "") -> str:
    url = f"{API}/calendars/{quote(cal_remote, safe='')}/events"
    return f"{url}/{quote(event_id, safe='')}" if event_id else url


async def get_event(creds: dict, cal_remote: str, event_id: str, client: httpx.AsyncClient) -> dict | None:
    resp = await _send(client, creds, "GET", _ev_url(cal_remote, event_id), "Google read failed")
    if resp.status_code in (404, 410):
        return None
    if resp.status_code != 200:
        raise write_error(resp, "Google read failed")
    return resp.json()


async def create(creds: dict, cal_remote: str, ev: dict, client: httpx.AsyncClient) -> dict:
    """Insert with our own id (`ev["ext_id"]`), so a retry after a lost reply cannot duplicate."""
    body = {**event_body(ev), "id": ev["ext_id"]}
    resp = await _send(client, creds, "POST", _ev_url(cal_remote), "Google create failed", json=body)
    if resp.status_code == 409:  # an earlier attempt got through, or it was deleted and is now restored
        resp = await _send(client, creds, "PATCH", _ev_url(cal_remote, ev["ext_id"]), "Google create failed",
                           json={**event_body(ev), "status": "confirmed"})
        if resp.status_code != 200:
            raise write_error(resp, "Google create failed (id already used)")
    if resp.status_code not in (200, 201):
        raise write_error(resp, "Google create failed")
    return _remote_of(resp.json())


async def _conflict(creds, cal_remote, event_id, client) -> Conflict:
    data = await get_event(creds, cal_remote, event_id, client)
    return Conflict("changed in Google", _updated_ms(data) if data else None)


async def update(creds: dict, cal_remote: str, remote: dict, ev: dict, client: httpx.AsyncClient,
                 force: bool = False) -> dict:
    eid = remote["id"]
    resp = await _send(client, creds, "PATCH", _ev_url(cal_remote, eid), "Google update failed",
                       json=event_body(ev), etag=None if force else remote.get("etag"))
    if resp.status_code == 412:
        raise await _conflict(creds, cal_remote, eid, client)
    if resp.status_code in (404, 410):
        raise ProviderError("The event no longer exists in Google")
    if resp.status_code != 200:
        raise write_error(resp, "Google update failed")
    return _remote_of(resp.json())


async def move(creds: dict, cal_remote: str, remote: dict, dest_remote: str, client: httpx.AsyncClient) -> dict:
    """Move the event (for an occurrence: its series) from `cal_remote` to the Google calendar `dest_remote`.

    The event keeps its id. Returns the remote ref of the moved event.
    """
    eid = remote.get("series") or remote["id"]
    url = f"{_ev_url(cal_remote, eid)}/move?destination={quote(dest_remote, safe='')}"
    resp = await _send(client, creds, "POST", url, "Google move failed")
    if resp.status_code in (404, 410):
        raise ProviderError("The event no longer exists in Google")
    if resp.status_code != 200:
        raise write_error(resp, "Google move failed")
    return _remote_of(resp.json())


async def delete(creds: dict, cal_remote: str, remote: dict, client: httpx.AsyncClient,
                 force: bool = False) -> None:
    """Delete the event, or its whole series when it is an occurrence of one."""
    eid = remote.get("series") or remote["id"]
    etag = None if force or remote.get("series") else remote.get("etag")
    # sendUpdates=none: deleting (also the original of a move to another account) never mails the guests.
    resp = await _send(client, creds, "DELETE", f"{_ev_url(cal_remote, eid)}?sendUpdates=none", "Google delete failed",
                       etag=etag)
    if resp.status_code in (200, 204, 404, 410):
        return
    if resp.status_code == 412:
        raise await _conflict(creds, cal_remote, eid, client)
    raise write_error(resp, "Google delete failed")


# ------------------------------------------------------- repeating series ----

def _start_of(when: dict) -> tuple[str, bool]:
    """A Google start as a stored value (date, or UTC "…Z") and whether it is all-day."""
    if when.get("date"):
        return when["date"], True
    return fmt_utc(parse_rfc3339(when["dateTime"])), False


async def _patch(creds, cal_remote, eid, body, etag, what, client) -> dict:
    resp = await _send(client, creds, "PATCH", _ev_url(cal_remote, eid), what, json=body, etag=etag)
    if resp.status_code == 412:
        raise await _conflict(creds, cal_remote, eid, client)
    if resp.status_code in (404, 410):
        raise ProviderError("The event no longer exists in Google")
    if resp.status_code != 200:
        raise write_error(resp, what)
    return resp.json()


async def _delete_id(creds, cal_remote, eid, etag, client) -> None:
    # sendUpdates=none: deleting (also the original of a move to another account) never mails the guests.
    resp = await _send(client, creds, "DELETE", f"{_ev_url(cal_remote, eid)}?sendUpdates=none", "Google delete failed",
                       etag=etag)
    if resp.status_code in (200, 204, 404, 410):
        return
    if resp.status_code == 412:
        raise await _conflict(creds, cal_remote, eid, client)
    raise write_error(resp, "Google delete failed")


def _series_body(ev: dict, master: dict) -> dict:
    """Our fields for the series master: the occurrence's change of start applied to the master's start."""
    body = event_body(ev)
    m_start, m_all_day = _start_of(master["start"])
    if m_all_day != ev["all_day"]:
        del body["start"], body["end"]  # all-day on/off for a whole series: left to Google itself
        return body
    delta = time_span(ev["occurrence_start"], ev["start"], m_all_day)
    start = time_shift(m_start, delta, m_all_day)
    end = time_shift(start, time_span(ev["start"], ev["end"], m_all_day), m_all_day)
    tz = master["start"].get("timeZone") or ev.get("tz")
    body["start"], body["end"] = _when(start, m_all_day, tz), _when(end, m_all_day, tz)
    return body


async def occurrence(creds: dict, cal_remote: str, remote: dict, ev: dict, op: str, client: httpx.AsyncClient,
                     force: bool = False) -> dict | None:
    """One occurrence is its own instance event in Google; the series is the master (`remote["series"]`)."""
    if op == "update":  # also brings back a deleted (cancelled) instance
        data = await _patch(creds, cal_remote, remote["id"], {**event_body(ev), "status": "confirmed"},
                            None if force else remote.get("etag"), "Google update failed", client)
        return _remote_of(data)
    if op == "delete":
        await _delete_id(creds, cal_remote, remote["id"], None if force else remote.get("etag"), client)
        return None
    master = await get_event(creds, cal_remote, remote["series"], client)
    if master is None or master.get("status") == "cancelled":
        if op.startswith("delete"):
            return None
        raise ProviderError("The repeating event no longer exists in Google")
    first = _start_of(master["start"])[0] == ev["occurrence_start"]
    whole = op.endswith("_all") or first  # "this and following" from the first one is the whole series
    if op.startswith("delete") and whole:
        await _delete_id(creds, cal_remote, master["id"], None, client)
        return None
    if whole:
        await _patch(creds, cal_remote, master["id"], _series_body(ev, master), master.get("etag"),
                     "Google update failed", client)
        return None
    # This and the following: the old series ends before this occurrence, a new one starts with it.
    rules = [r for r in master.get("recurrence") or [] if r.upper().startswith("RRULE:")]
    rest = [r for r in master.get("recurrence") or [] if not r.upper().startswith("RRULE:")]
    ended = [f"RRULE:{rrule_until(r[6:], ev['occurrence_start'], ev['all_day'])}" for r in rules]
    await _patch(creds, cal_remote, master["id"], {"recurrence": ended + rest}, master.get("etag"),
                 "Google update failed", client)
    if op.startswith("delete"):
        return None
    body = {**event_body(ev), "id": ev["new_ext_id"], "recurrence": [f"RRULE:{rrule_without_count(r[6:])}" for r in rules]}
    resp = await _send(client, creds, "POST", _ev_url(cal_remote), "Google create failed", json=body)
    if resp.status_code not in (200, 201, 409):  # 409: an earlier attempt got through
        raise write_error(resp, "Google create failed")
    return None
