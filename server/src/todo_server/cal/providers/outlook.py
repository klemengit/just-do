"""Outlook / Microsoft 365 via Graph (OAuth). Read only."""

from __future__ import annotations

import time
from datetime import datetime
from urllib.parse import quote, urlencode

import httpx

from .common import (
    ProviderError, ReauthRequired, error_message, find_meeting_url, fmt_utc,
    html_to_plain_text, parse_rfc3339, to_utc,
)

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["openid", "profile", "offline_access", "User.Read", "Calendars.ReadWrite"]


def _base(cfg: dict) -> str:
    return f"https://login.microsoftonline.com/{cfg.get('tenant') or 'common'}/oauth2/v2.0"


def auth_url(state: str, redirect_uri: str, cfg: dict) -> str:
    return _base(cfg) + "/authorize?" + urlencode({
        "client_id": cfg["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "response_mode": "query",
        "scope": " ".join(SCOPES),
        "prompt": "select_account",
        "state": state,
    })


async def _token(client, cfg, data: dict) -> dict:
    data = {**data, "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
            "scope": " ".join(SCOPES)}
    try:
        resp = await client.post(_base(cfg) + "/token", data=data)
    except httpx.HTTPError as exc:
        raise ProviderError(f"Outlook sign-in failed: {exc}") from exc
    if resp.status_code != 200:
        if data.get("grant_type") == "refresh_token" and (
                "invalid_grant" in resp.text or "interaction_required" in resp.text):
            raise ReauthRequired("Outlook access was revoked or expired. Connect the account again.")
        raise ProviderError(f"Outlook sign-in failed ({error_message(resp)})")
    return resp.json()


def _expires(tok) -> int:
    return int(time.time() * 1000) + int(tok.get("expires_in", 3600)) * 1000


async def exchange(code: str, redirect_uri: str, cfg: dict, client: httpx.AsyncClient) -> dict:
    tok = await _token(client, cfg, {"grant_type": "authorization_code", "code": code,
                                     "redirect_uri": redirect_uri})
    try:
        me = (await client.get(f"{GRAPH}/me", headers={"Authorization": f"Bearer {tok['access_token']}"})).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ProviderError(f"Could not read the Outlook profile: {exc}") from exc
    email = me.get("mail") or me.get("userPrincipalName")
    if not email:
        raise ProviderError("Outlook did not return an email address")
    if not tok.get("refresh_token"):
        raise ProviderError("Outlook did not grant offline access")
    return {"access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
            "expires_at": _expires(tok), "email": email, "name": me.get("displayName") or email}


async def ensure_fresh(creds: dict, cfg: dict, client: httpx.AsyncClient) -> tuple[dict, bool]:
    if creds.get("expires_at", 0) > time.time() * 1000 + 60_000 or not creds.get("refresh_token"):
        return creds, False
    tok = await _token(client, cfg, {"grant_type": "refresh_token", "refresh_token": creds["refresh_token"]})
    new = dict(creds)
    new["access_token"] = tok["access_token"]
    new["expires_at"] = _expires(tok)
    if tok.get("refresh_token"):
        new["refresh_token"] = tok["refresh_token"]
    return new, True


async def _get(client, creds, url, params=None, headers=None):
    h = {"Authorization": f"Bearer {creds['access_token']}", **(headers or {})}
    try:
        resp = await client.get(url, params=params, headers=h)
    except httpx.HTTPError as exc:
        raise ProviderError(f"Outlook request failed: {exc}") from exc
    if resp.status_code == 401:
        raise ReauthRequired("Outlook access was revoked or expired. Connect the account again.")
    if resp.status_code != 200:
        raise ProviderError(f"Outlook error ({error_message(resp)})")
    return resp.json()


async def _pages(client, creds, url, params, headers=None):
    while url:
        data = await _get(client, creds, url, params, headers)
        for item in data.get("value", []):
            yield item
        url, params = data.get("@odata.nextLink"), None


async def discover(creds: dict, client: httpx.AsyncClient) -> list[dict]:
    out = []
    async for c in _pages(client, creds, f"{GRAPH}/me/calendars", {"$top": 100}):
        color = c.get("hexColor") or None
        if color and not (len(color) == 7 and color.startswith("#")):
            color = None
        out.append({"remote_id": c["id"], "name": c.get("name") or "Calendar", "color": color})
    return out


def _status(s: str) -> str:
    return {"accepted": "accepted", "declined": "declined", "tentativelyAccepted": "tentative",
            "none": "needsAction", "notResponded": "needsAction"}.get(s, "needsAction")


def _convert(e: dict) -> dict | None:
    if e.get("isCancelled"):
        return None
    all_day = bool(e.get("isAllDay"))
    s, en = e["start"]["dateTime"], e["end"]["dateTime"]
    if all_day:
        start, end = s[:10], en[:10]
    else:
        # Requested in UTC; Graph omits the Z.
        start, end = fmt_utc(parse_rfc3339(s)), fmt_utc(parse_rfc3339(en))
    location = (e.get("location") or {}).get("displayName", "")
    body = e.get("body") or {}
    desc = body.get("content") or e.get("bodyPreview") or ""
    desc = html_to_plain_text(desc, max_len=4000)
    att = [{"email": (a.get("emailAddress") or {}).get("address", ""),
            "name": (a.get("emailAddress") or {}).get("name", ""),
            "status": _status((a.get("status") or {}).get("response", ""))}
           for a in e.get("attendees") or [] if a.get("type") != "resource"]
    master = e.get("seriesMasterId")
    online = (e.get("onlineMeeting") or {}).get("joinUrl") or e.get("onlineMeetingUrl")
    return {
        "ext_id": e["id"],
        "title": (e.get("subject") or "").strip() or "(no title)",
        "all_day": all_day,
        "start": start,
        "end": end,
        "tz": "UTC",
        "location": html_to_plain_text(location),
        "notes": desc,
        "url": e.get("webLink"),
        "meeting_url": online or find_meeting_url(location, body.get("content") or e.get("bodyPreview")),
        "attendees": att or None,
        "series_id": master,
        "occurrence_start": (start if master else None),
    }


async def fetch(creds: dict, remote_id: str, start: datetime, end: datetime,
                client: httpx.AsyncClient) -> list[dict]:
    url = f"{GRAPH}/me/calendars/{quote(remote_id, safe='')}/calendarView"
    params = {
        "startDateTime": fmt_utc(to_utc(start)),
        "endDateTime": fmt_utc(to_utc(end)),
        "$top": 250,
        "$orderby": "start/dateTime",
        "$select": "id,subject,start,end,isAllDay,isCancelled,location,webLink,bodyPreview,body,"
                   "attendees,seriesMasterId,onlineMeeting,onlineMeetingUrl",
    }
    headers = {"Prefer": 'outlook.timezone="UTC", outlook.body-content-type="text"'}
    out = []
    async for e in _pages(client, creds, url, params, headers):
        ev = _convert(e)
        if ev:
            out.append(ev)
    return out
