"""CalDAV: discovery (RFC 6764/4791) and time-range REPORT with local expansion."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urljoin, urlsplit

import httpx
import icalendar

from .common import (
    Conflict, ProviderError, Transient, error_message, fmt_date, fmt_utc, limited_request, parse_rfc3339, rrule_until,
    rrule_without_count, time_span, to_utc, write_error,
)
from .ics import expand_parts

D = "{DAV:}"
C = "{urn:ietf:params:xml:ns:caldav}"
APPLE = "{http://apple.com/ns/ical/}"

_PRINCIPAL_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>'
)
_HOME_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
    "<d:prop><c:calendar-home-set/></d:prop></d:propfind>"
)
_LIST_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
    'xmlns:i="http://apple.com/ns/ical/" xmlns:cs="http://calendarserver.org/ns/">'
    "<d:prop><d:resourcetype/><d:displayname/><i:calendar-color/>"
    "<c:supported-calendar-component-set/><d:current-user-privilege-set/></d:prop></d:propfind>"
)


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def _auth(creds: dict) -> httpx.BasicAuth:
    return httpx.BasicAuth(creds.get("username", ""), creds.get("password", ""))


MAX_DAV_BYTES = 5 * 1024 * 1024
MAX_REPORT_BYTES = 30 * 1024 * 1024
DAV_DEADLINE = 30.0


async def _dav(client, method, url, creds, body, depth=None, max_bytes=MAX_DAV_BYTES):
    headers = {"Content-Type": "application/xml; charset=utf-8"}
    if depth is not None:
        headers["Depth"] = depth
    return await limited_request(client, method, url, max_bytes=max_bytes, deadline=DAV_DEADLINE,
                                 what=f"the CalDAV {method} answer", content=body.encode(), headers=headers,
                                 auth=_auth(creds), follow_redirects=True)


def _responses(text: str):
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    return root.findall(f"{D}response")


def _ok_prop(response):
    for ps in response.findall(f"{D}propstat"):
        if "200" in (ps.findtext(f"{D}status") or ""):
            return ps.find(f"{D}prop")
    return None


def _href_prop(response, tag: str) -> str | None:
    prop = _ok_prop(response)
    if prop is None:
        return None
    el = prop.find(tag)
    if el is None:
        return None
    href = el.findtext(f"{D}href")
    return href.strip() if href and href.strip() else None


async def _find_principal(server, creds, client) -> str:
    base = server.rstrip("/")
    for path in ("/", "/.well-known/caldav"):
        try:
            resp = await _dav(client, "PROPFIND", base + path, creds, _PRINCIPAL_BODY, "0")
        except ProviderError:
            continue
        if resp.status_code != 207:
            continue
        for r in _responses(resp.text):
            href = _href_prop(r, f"{D}current-user-principal")
            if href:
                return urljoin(base + "/", href)
    raise ProviderError(
        "CalDAV discovery failed: could not find the account. Check the server address and credentials."
    )


async def _find_home(principal, creds, client) -> str:
    resp = await _dav(client, "PROPFIND", principal, creds, _HOME_BODY, "0")
    if resp.status_code != 207:
        raise ProviderError("CalDAV: no response from the account address")
    for r in _responses(resp.text):
        href = _href_prop(r, f"{C}calendar-home-set")
        if href:
            return urljoin(_origin(principal) + "/", href)
    raise ProviderError("CalDAV: could not find the calendar home")


async def discover(creds: dict, client: httpx.AsyncClient) -> list[dict]:
    server = (creds.get("server") or "").strip()
    if not server.lower().startswith(("http://", "https://")):
        raise ProviderError("The CalDAV server address must start with https://")
    principal = await _find_principal(server, creds, client)
    home = await _find_home(principal, creds, client)
    resp = await _dav(client, "PROPFIND", home, creds, _LIST_BODY, "1")
    if resp.status_code != 207:
        return []
    out = []
    for r in _responses(resp.text):
        prop = _ok_prop(r)
        if prop is None:
            continue
        rt = prop.find(f"{D}resourcetype")
        if rt is None or rt.find(f"{C}calendar") is None:
            continue
        comps = prop.find(f"{C}supported-calendar-component-set")
        if comps is not None:
            names = [c.get("name", "").upper() for c in comps.findall(f"{C}comp")]
            if "VEVENT" not in names:
                continue
        href = (r.findtext(f"{D}href") or "").strip()
        if not href:
            continue
        url = urljoin(_origin(home) + "/", href)
        name = (prop.findtext(f"{D}displayname") or "").strip() \
            or url.rstrip("/").rsplit("/", 1)[-1] or "Calendar"
        color = (prop.findtext(f"{APPLE}calendar-color") or "").strip()[:7]
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            color = None
        out.append({"remote_id": url, "name": name, "color": color, "writable": _writable(prop)})
    return out


_WRITE_PRIVS = {"write", "write-content", "all", "bind"}


def _writable(prop) -> bool:
    """False only when the server lists our privileges and none of them allows writing."""
    ps = prop.find(f"{D}current-user-privilege-set")
    if ps is None:
        return True
    names = {child.tag.split("}")[-1] for priv in ps.findall(f"{D}privilege") for child in priv}
    return bool(names & _WRITE_PRIVS)


def _ical_utc(dt: datetime) -> str:
    return to_utc(dt).strftime("%Y%m%dT%H%M%SZ")


async def fetch(creds: dict, remote_id: str, start: datetime, end: datetime,
                client: httpx.AsyncClient) -> list[dict]:
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
        "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
        '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
        f'<c:time-range start="{_ical_utc(start)}" end="{_ical_utc(end)}"/>'
        "</c:comp-filter></c:comp-filter></c:filter></c:calendar-query>"
    )
    resp = await _dav(client, "REPORT", remote_id, creds, body, "1", MAX_REPORT_BYTES)
    if resp.status_code == 404:
        return []
    if resp.status_code != 207:
        raise ProviderError(f"CalDAV REPORT returned {resp.status_code}")
    # Merge every resource into one calendar so overrides stored in a separate
    # resource still find their series.
    parts: list[str] = []
    refs: list[dict] = []  # href and etag of each part
    for r in _responses(resp.text):
        prop = _ok_prop(r)
        data = prop.findtext(f"{C}calendar-data") if prop is not None else None
        if not data:
            continue
        parts.append(data)
        refs.append({
            "href": urljoin(_origin(remote_id) + "/", (r.findtext(f"{D}href") or "").strip()),
            "etag": (prop.findtext(f"{D}getetag") or "").strip() or None,
        })
    if not parts:
        return []
    res = await expand_parts(parts, start, end, strict=False)
    where: dict[str, dict] = {}  # UID -> {href, etag} of the resource that holds it
    for ref, uids in zip(refs, res["uids"]):
        for u in uids:
            where.setdefault(u, ref)
    seen: set[str] = set()
    out = []
    for occ in res["events"]:
        if occ["ext_id"] in seen:
            continue
        seen.add(occ["ext_id"])
        uid = occ["series_id"] or occ["ext_id"]
        if uid in where:
            occ["remote"] = {"uid": uid, **where[uid]}
        out.append(occ)
    return out


# ---------------------------------------------------------------- write ----

async def _req(client, method, url, creds, what, body=None, headers=None):
    h = dict(headers or {})
    if body is not None:
        h["Content-Type"] = "text/calendar; charset=utf-8"
    try:
        resp = await client.request(method, url, content=body.encode() if body is not None else None,
                                    headers=h, auth=_auth(creds), follow_redirects=True)
    except httpx.HTTPError as exc:
        raise Transient(f"{what}: {exc}") from exc
    if resp.status_code == 401:
        raise ProviderError(f"{what}: the server refused the user name or password")
    if resp.status_code == 403:
        raise ProviderError(f"{what}: the calendar is read-only for this account ({error_message(resp)})")
    return resp


def _set_props(ve, ev: dict) -> None:
    for key in ("SUMMARY", "LOCATION", "DESCRIPTION", "DTSTART", "DTEND", "DURATION", "DTSTAMP", "LAST-MODIFIED"):
        ve.pop(key, None)
    ve.add("summary", ev["title"])
    if ev.get("location"):
        ve.add("location", ev["location"])
    if ev.get("notes"):
        ve.add("description", ev["notes"])
    if ev["all_day"]:
        ve.add("dtstart", date.fromisoformat(ev["start"]))
        ve.add("dtend", date.fromisoformat(ev["end"]))
    else:
        ve.add("dtstart", parse_rfc3339(ev["start"]))
        ve.add("dtend", parse_rfc3339(ev["end"]))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    ve.add("dtstamp", now)
    ve.add("last-modified", now)


def new_ical(ev: dict) -> str:
    cal = icalendar.Calendar()
    cal.add("prodid", "-//todo//calendar//EN")
    cal.add("version", "2.0")
    ve = icalendar.Event()
    ve.add("uid", ev["ext_id"])
    _set_props(ve, ev)
    cal.add_component(ve)
    return cal.to_ical().decode()


def edit_ical(data: str, uid: str, ev: dict) -> str:
    """The resource with our fields replaced on the master VEVENT of `uid` (other properties kept)."""
    try:
        cal = icalendar.Calendar.from_ical(data)
    except Exception as exc:
        raise ProviderError(f"CalDAV: could not read the event: {exc}") from exc
    for ve in cal.walk("VEVENT"):
        if str(ve.get("UID")) == uid and ve.get("RECURRENCE-ID") is None:
            _set_props(ve, ev)
            ve["SEQUENCE"] = int(ve.get("SEQUENCE", 0)) + 1
            return cal.to_ical().decode()
    raise ProviderError("CalDAV: the event is missing from its resource")


def _modified_ms(data: str, uid: str) -> int | None:
    try:
        cal = icalendar.Calendar.from_ical(data)
    except Exception:
        return None
    for ve in cal.walk("VEVENT"):
        if str(ve.get("UID")) == uid and ve.get("RECURRENCE-ID") is None:
            lm = ve.get("LAST-MODIFIED") or ve.get("DTSTAMP")
            if lm is not None and isinstance(lm.dt, datetime):
                return int(to_utc(lm.dt).timestamp() * 1000)
    return None


async def _get(creds, href, client) -> tuple[str, str | None] | None:
    resp = await _req(client, "GET", href, creds, "CalDAV read failed")
    if resp.status_code in (404, 410):
        return None
    if resp.status_code != 200:
        raise write_error(resp, "CalDAV read failed")
    return resp.text, resp.headers.get("ETag")


def event_href(cal_url: str, uid: str) -> str:
    return cal_url.rstrip("/") + "/" + quote(uid, safe="") + ".ics"


async def create(creds: dict, cal_remote: str, ev: dict, client: httpx.AsyncClient) -> dict:
    """PUT a new resource named after the UID; If-None-Match makes a retry harmless."""
    href = event_href(cal_remote, ev["ext_id"])
    resp = await _req(client, "PUT", href, creds, "CalDAV create failed", new_ical(ev), {"If-None-Match": "*"})
    if resp.status_code == 412:  # an earlier attempt got through
        got = await _get(creds, href, client)
        return {"uid": ev["ext_id"], "href": href, "etag": got[1] if got else None}
    if resp.status_code not in (200, 201, 204):
        raise write_error(resp, "CalDAV create failed")
    return {"uid": ev["ext_id"], "href": href, "etag": resp.headers.get("ETag")}


async def update(creds: dict, cal_remote: str, remote: dict, ev: dict, client: httpx.AsyncClient,
                 force: bool = False) -> dict:
    href, uid = remote["href"], remote["uid"]
    got = await _get(creds, href, client)
    if got is None:
        raise ProviderError("The event no longer exists on the CalDAV server")
    data, etag = got
    if not force and remote.get("etag") and etag and etag != remote["etag"]:
        raise Conflict("changed on the CalDAV server", _modified_ms(data, uid))
    headers = {"If-Match": etag} if etag else {}
    resp = await _req(client, "PUT", href, creds, "CalDAV update failed", edit_ical(data, uid, ev), headers)
    if resp.status_code == 412:
        raise Conflict("changed on the CalDAV server")
    if resp.status_code not in (200, 201, 204):
        raise write_error(resp, "CalDAV update failed")
    return {"uid": uid, "href": href, "etag": resp.headers.get("ETag")}


async def delete(creds: dict, cal_remote: str, remote: dict, client: httpx.AsyncClient,
                 force: bool = False) -> None:
    """Delete the resource (for a repeating event: the whole series)."""
    href = remote["href"]
    headers = {} if force or not remote.get("etag") else {"If-Match": remote["etag"]}
    resp = await _req(client, "DELETE", href, creds, "CalDAV delete failed", None, headers)
    if resp.status_code in (200, 204, 404, 410):
        return
    if resp.status_code == 412:
        got = await _get(creds, href, client)
        if got is None:
            return
        raise Conflict("changed on the CalDAV server", _modified_ms(got[0], remote["uid"]))
    raise write_error(resp, "CalDAV delete failed")


# ------------------------------------------------------- repeating series ----

def _read(data: str) -> icalendar.Calendar:
    try:
        return icalendar.Calendar.from_ical(data)
    except Exception as exc:
        raise ProviderError(f"CalDAV: could not read the event: {exc}") from exc


def _master(cal, uid: str):
    for ve in cal.walk("VEVENT"):
        if str(ve.get("UID")) == uid and ve.get("RECURRENCE-ID") is None:
            return ve
    raise ProviderError("CalDAV: the event is missing from its resource")


def _stored(v) -> str:
    """A DTSTART/RECURRENCE-ID/EXDATE value as we store a start: date, or UTC "…Z"."""
    return fmt_date(v) if not isinstance(v, datetime) else fmt_utc(v)


def _in_master_form(master, value: str, all_day: bool):
    """A stored start as a value of the master's DTSTART kind (date, zoned, UTC or floating time)."""
    if all_day:
        return date.fromisoformat(value)
    dt = parse_rfc3339(value)
    m = master["DTSTART"].dt
    if isinstance(m, datetime) and m.tzinfo is not None:
        return dt.astimezone(m.tzinfo)
    if isinstance(m, datetime):
        return dt.replace(tzinfo=None)
    return dt


def _overrides(cal, uid: str):
    return [ve for ve in cal.walk("VEVENT") if str(ve.get("UID")) == uid and ve.get("RECURRENCE-ID") is not None]


def _drop(cal, comps) -> None:
    for ve in comps:
        cal.subcomponents.remove(ve)


def _exdates(master) -> list:
    ex = master.get("EXDATE")
    return [] if ex is None else ex if isinstance(ex, list) else [ex]


def _drop_exdate(master, occ: str) -> None:
    """Take `occ` out of the master's EXDATEs (an occurrence brought back)."""
    keep = [d.dt for prop in _exdates(master) for d in prop.dts if _stored(d.dt) != occ]
    master.pop("EXDATE", None)
    for d in keep:
        master.add("exdate", d)


def _shifted_series(cal, master, ev: dict) -> None:
    """Our fields on the master, its start moved as the occurrence's start moved (with its EXDATEs and
    the RECURRENCE-IDs of its overrides, so they still name the same occurrences)."""
    old_start, old_end = master["DTSTART"].dt, (master.get("DTEND") or master["DTSTART"]).dt
    m_all_day = not isinstance(old_start, datetime)
    _set_props(master, ev)
    master.pop("DTSTART"), master.pop("DTEND")
    if m_all_day != ev["all_day"]:  # all-day on/off for the whole series: times kept
        start, end = old_start, old_end
    elif m_all_day:
        start = old_start + timedelta(days=time_span(ev["occurrence_start"], ev["start"], True))
        end = start + timedelta(days=time_span(ev["start"], ev["end"], True))
    else:
        start = old_start + timedelta(seconds=time_span(ev["occurrence_start"], ev["start"], False))
        end = start + timedelta(seconds=time_span(ev["start"], ev["end"], False))
    master.add("dtstart", start)
    master.add("dtend", end)
    master["SEQUENCE"] = int(master.get("SEQUENCE", 0)) + 1
    delta = start - old_start
    if delta:
        ex = [d.dt + delta for prop in _exdates(master) for d in prop.dts]
        master.pop("EXDATE", None)
        for d in ex:
            master.add("exdate", d)
        for ve in _overrides(cal, str(master["UID"])):
            rid = ve["RECURRENCE-ID"].dt + delta
            ve.pop("RECURRENCE-ID")
            ve.add("recurrence-id", rid)


def _split_off(cal, master, ev: dict) -> str:
    """A new resource for the series that starts at this occurrence (`ev["new_ext_id"]`), in the master's zone."""
    new = icalendar.Calendar()
    new.add("prodid", "-//todo//calendar//EN")
    new.add("version", "2.0")
    for tz in cal.walk("VTIMEZONE"):
        new.add_component(tz)
    ve = icalendar.Event()
    ve.add("uid", ev["new_ext_id"])
    _set_props(ve, ev)
    if not ev["all_day"]:
        for key, value in (("DTSTART", ev["start"]), ("DTEND", ev["end"])):
            ve.pop(key)
            ve.add(key.lower(), _in_master_form(master, value, False))
    ve["RRULE"] = icalendar.vRecur.from_ical(rrule_without_count(master["RRULE"].to_ical().decode()))
    new.add_component(ve)
    return new.to_ical().decode()


async def _put(creds, href, body, etag, what, client) -> dict:
    resp = await _req(client, "PUT", href, creds, what, body, {"If-Match": etag} if etag else {})
    if resp.status_code == 412:
        raise Conflict("changed on the CalDAV server")
    if resp.status_code not in (200, 201, 204):
        raise write_error(resp, what)
    return resp


async def occurrence(creds: dict, cal_remote: str, remote: dict, ev: dict, op: str, client: httpx.AsyncClient,
                     force: bool = False) -> dict | None:
    """A series is one resource: an occurrence is changed by a RECURRENCE-ID override (or an EXDATE)
    in it, "this and following" sets UNTIL on its RRULE and puts the new series in a resource of its own.

    The resource's ETag is shared by all occurrences, so it is checked against the copy just read
    (If-Match), not the one stored with the occurrence.
    """
    href, uid = remote["href"], remote["uid"]
    got = await _get(creds, href, client)
    if got is None:
        if op.startswith("delete"):
            return None
        raise ProviderError("The event no longer exists on the CalDAV server")
    data, etag = got
    cal = _read(data)
    master = _master(cal, uid)
    occ = ev["occurrence_start"]
    all_day = not isinstance(master["DTSTART"].dt, datetime)  # the form `occ` has
    same = [ve for ve in _overrides(cal, uid) if _stored(ve["RECURRENCE-ID"].dt) == occ]
    first = _stored(master["DTSTART"].dt) == occ
    if op in ("update", "delete"):
        _drop(cal, same)
        if op == "delete":
            master.add("exdate", _in_master_form(master, occ, all_day))
        else:
            _drop_exdate(master, occ)
            ve = icalendar.Event()
            ve.add("uid", uid)
            ve.add("recurrence-id", _in_master_form(master, occ, all_day))
            _set_props(ve, ev)
            ve["SEQUENCE"] = int(master.get("SEQUENCE", 0))
            cal.add_component(ve)
        resp = await _put(creds, href, cal.to_ical().decode(), etag, "CalDAV update failed", client)
        return {"uid": uid, "href": href, "etag": resp.headers.get("ETag")}
    whole = op.endswith("_all") or first
    if op.startswith("delete") and whole:
        await delete(creds, cal_remote, {**remote, "etag": etag}, client, force=True)
        return None
    if whole:
        _shifted_series(cal, master, ev)
        await _put(creds, href, cal.to_ical().decode(), etag, "CalDAV update failed", client)
        return None
    # This and the following: the old series ends before this occurrence, a new one starts with it.
    rule = master["RRULE"].to_ical().decode()
    new_ics = None if op.startswith("delete") else _split_off(cal, master, ev)
    master["RRULE"] = icalendar.vRecur.from_ical(rrule_until(rule, occ, all_day))
    master["SEQUENCE"] = int(master.get("SEQUENCE", 0)) + 1
    _drop(cal, [ve for ve in _overrides(cal, uid) if _stored(ve["RECURRENCE-ID"].dt) >= occ])
    await _put(creds, href, cal.to_ical().decode(), etag, "CalDAV update failed", client)
    if new_ics is not None:
        new_href = event_href(cal_remote, ev["new_ext_id"])
        resp = await _req(client, "PUT", new_href, creds, "CalDAV create failed", new_ics, {"If-None-Match": "*"})
        if resp.status_code not in (200, 201, 204, 412):  # 412: an earlier attempt got through
            raise write_error(resp, "CalDAV create failed")
    return None
