"""Writing events to Google and CalDAV: queue, push, conflicts, errors, mirror, scope.

Every HTTP call goes to an in-memory fake server through httpx.MockTransport; any
other host fails the test, so no real account is ever contacted.
"""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import httpx
import icalendar
import pytest

from conftest import uid
from todo_server.cal import mirror, providers, push

FULL = "openid https://www.googleapis.com/auth/calendar"
READONLY = "openid https://www.googleapis.com/auth/calendar.readonly"
GCAL = "me@example.com"
WORK = "work@group.calendar.google.com"


def day(n):
    return (datetime.now(UTC) + timedelta(days=n)).strftime("%Y-%m-%d")


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGoogle:
    def __init__(self):
        self.events: dict[str, dict] = {}  # id -> Google event of GCAL
        self.work: dict[str, dict] = {}  # id -> Google event of WORK (a second writable calendar)
        self.n = 0
        self.scope = FULL
        self.fail: dict[str, tuple[int, str]] = {}  # method -> (status, body) for the next write
        self.log: list[tuple[str, str, str | None]] = []
        self.bodies: list[tuple[str, str | None, dict]] = []  # (method, id, JSON body) of PATCH and POST
        self.send_updates: list[str | None] = []  # the sendUpdates parameter of every DELETE

    def stamp(self, e, when=None):
        self.n += 1
        e["etag"] = f'"g{self.n}"'
        e["updated"] = iso(when or datetime.now(UTC))

    def put(self, id, title, n=1, **extra):
        e = {"id": id, "summary": title, "status": "confirmed",
             "start": {"date": day(n)}, "end": {"date": day(n + 1)}, **extra}
        self.stamp(e)
        self.events[id] = e
        return e

    def handle(self, req):
        if req.url.path == "/tokeninfo":
            return httpx.Response(200, json={"scope": self.scope})
        path = req.url.path.removeprefix("/calendar/v3")
        if path == "/users/me/calendarList":
            return httpx.Response(200, json={"items": [
                {"id": GCAL, "summary": "Me", "accessRole": "owner"},
                {"id": "hol", "summary": "Holidays", "accessRole": "reader"},
                {"id": WORK, "summary": "Work", "accessRole": "writer"},
            ]})
        if req.url.path.endswith("/move"):
            return self.move(req)
        m = re.fullmatch(r"/calendars/([^/]+)/events(?:/([^/]+))?", req.url.raw_path.decode().split("?")[0]
                         .removeprefix("/calendar/v3"))
        assert m and unquote(m.group(1)) in (GCAL, "hol", WORK), req.url
        eid = unquote(m.group(2)) if m.group(2) else None
        events = self.work if unquote(m.group(1)) == WORK else self.events
        if unquote(m.group(1)) == "hol":
            return httpx.Response(200, json={"items": []})
        if req.method != "GET":
            self.log.append((req.method, eid, req.headers.get("If-Match")))
            if req.method == "DELETE":
                self.send_updates.append(req.url.params.get("sendUpdates"))
            if req.method in ("PATCH", "POST"):
                self.bodies.append((req.method, eid, json.loads(req.content)))
            if req.method in self.fail:
                status, body = self.fail.pop(req.method)
                return httpx.Response(status, text=body)
        if eid is None and req.method == "GET":
            return httpx.Response(200, json={"items": [  # singleEvents: no series masters
                e for e in events.values() if e["status"] != "cancelled" and "recurrence" not in e]})
        if eid is None and req.method == "POST":
            body = json.loads(req.content)
            if body["id"] in events:
                return httpx.Response(409, json={"error": {"message": "duplicate"}})
            e = {"status": "confirmed", **body}
            self.stamp(e)
            events[e["id"]] = e
            return httpx.Response(200, json=e)
        e = events.get(eid)
        if e is None:
            return httpx.Response(404)
        if req.method == "GET":
            return httpx.Response(200, json=e)
        if req.headers.get("If-Match") and req.headers["If-Match"] != e["etag"]:
            return httpx.Response(412, json={"error": {"message": "precondition failed"}})
        if req.method == "PATCH":
            e.update(json.loads(req.content))
            self.stamp(e)
            return httpx.Response(200, json=e)
        if req.method == "DELETE":
            for x in events.values():
                if x["id"] == eid or x.get("recurringEventId") == eid:
                    x["status"] = "cancelled"
            return httpx.Response(204)
        return httpx.Response(405)

    def move(self, req):
        """POST .../events/{id}/move?destination=...: the event keeps its id."""
        m = re.fullmatch(r"/calendars/([^/]+)/events/([^/]+)/move", req.url.raw_path.decode().split("?")[0]
                         .removeprefix("/calendar/v3"))
        src, eid, dest = unquote(m.group(1)), unquote(m.group(2)), req.url.params["destination"]
        self.log.append(("MOVE", eid, f"{src}>{dest}"))
        stores = {GCAL: self.events, WORK: self.work}
        e = stores[src].get(eid)
        if e is None or dest not in stores or "MOVE" in self.fail:
            status, body = self.fail.pop("MOVE", (404, ""))
            return httpx.Response(status, text=body)
        del stores[src][eid]
        stores[dest][eid] = e
        for x in list(stores[src].values()):  # instances of a moved series move with it
            if x.get("recurringEventId") == eid:
                del stores[src][x["id"]]
                stores[dest][x["id"]] = x
        self.stamp(e)
        return httpx.Response(200, json=e)


DAV = "https://dav.example.com"
CAL_PATH = "/cal/home/work/"
NS = 'xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"'


def _ms(*parts):
    return httpx.Response(207, text=f'<?xml version="1.0"?><d:multistatus {NS}>{"".join(parts)}</d:multistatus>')


def _r(href, prop):
    return (f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{prop}</d:prop>"
            "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>")


class FakeDav:
    def __init__(self):
        self.objects: dict[str, tuple[str, str]] = {}  # path -> (ics, etag)
        self.n = 0
        self.privs = "<d:privilege><d:read/></d:privilege><d:privilege><d:write/></d:privilege>"
        self.log: list[tuple[str, str, dict]] = []

    def store(self, path, ics):
        self.n += 1
        self.objects[path] = (ics, f'"d{self.n}"')
        return self.objects[path][1]

    def handle(self, req):
        path, body = req.url.path, req.content.decode()
        if req.method in ("PUT", "DELETE"):
            self.log.append((req.method, path, {k: req.headers.get(k) for k in ("If-Match", "If-None-Match")}))
        if req.method == "PROPFIND":
            if "current-user-principal" in body:
                return _ms(_r(path, "<d:current-user-principal><d:href>/p/u/</d:href></d:current-user-principal>"))
            if "calendar-home-set" in body:
                return _ms(_r(path, "<c:calendar-home-set><d:href>/cal/home/</d:href></c:calendar-home-set>"))
            return _ms(_r(CAL_PATH, "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
                                    f"<d:displayname>Work</d:displayname><d:current-user-privilege-set>{self.privs}"
                                    "</d:current-user-privilege-set>"))
        if req.method == "REPORT":
            return _ms(*(_r(p, f"<d:getetag>{et}</d:getetag><c:calendar-data><![CDATA[{ics}]]></c:calendar-data>")
                         for p, (ics, et) in self.objects.items()))
        cur = self.objects.get(path)
        if req.method == "GET":
            return httpx.Response(404) if cur is None else httpx.Response(200, text=cur[0], headers={"ETag": cur[1]})
        if req.method == "PUT":
            if req.headers.get("If-None-Match") == "*" and cur is not None:
                return httpx.Response(412)
            if req.headers.get("If-Match") and (cur is None or cur[1] != req.headers["If-Match"]):
                return httpx.Response(412)
            return httpx.Response(201 if cur is None else 204, headers={"ETag": self.store(path, body)})
        if req.method == "DELETE":
            if cur is None:
                return httpx.Response(404)
            if req.headers.get("If-Match") and cur[1] != req.headers["If-Match"]:
                return httpx.Response(412)
            del self.objects[path]
            return httpx.Response(204)
        return httpx.Response(405)

    def summary(self, path):
        cal = icalendar.Calendar.from_ical(self.objects[path][0])
        return str(next(iter(cal.walk("VEVENT")))["SUMMARY"])

    def edit(self, path, title, modified):
        ics = self.objects[path][0]
        cal = icalendar.Calendar.from_ical(ics)
        ve = next(iter(cal.walk("VEVENT")))
        ve["SUMMARY"] = title
        ve.pop("LAST-MODIFIED", None)
        ve.add("last-modified", modified)
        self.store(path, cal.to_ical().decode())


class Net:
    def __init__(self):
        self.google, self.dav = FakeGoogle(), FakeDav()

    def handle(self, req):
        host = req.url.host
        if host in ("www.googleapis.com", "oauth2.googleapis.com"):
            return self.google.handle(req)
        if host == "dav.example.com":
            return self.dav.handle(req)
        raise AssertionError(f"unexpected request to {req.url}")

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))


@pytest.fixture
def net(monkeypatch):
    n = Net()
    monkeypatch.setattr(mirror, "new_client", n.client)
    monkeypatch.setenv("CAL_GOOGLE_CLIENT_ID", "gid")
    monkeypatch.setenv("CAL_GOOGLE_CLIENT_SECRET", "gsecret")
    monkeypatch.setenv("TODO_PUBLIC_URL", "https://todo.example.com/")
    state = {}

    def auth_url(st, redirect_uri, cfg):
        state["state"] = st
        return "https://accounts.example/auth"

    async def exchange(code, redirect_uri, cfg, client):
        creds = {"access_token": "at", "refresh_token": "rt", "email": "me@example.com",
                 "expires_at": int((datetime.now(UTC) + timedelta(days=1)).timestamp() * 1000)}
        if n.google.scope is not None:
            creds["scope"] = n.google.scope
        return creds

    monkeypatch.setattr(providers.google, "auth_url", auth_url)
    monkeypatch.setattr(providers.google, "exchange", exchange)
    n.state = state
    return n


# --- helpers ----------------------------------------------------------------------------


def csync(c, changes=(), since=0):
    r = c.post("/api/cal/sync", {"since": since, "pull": True, "changes": list(changes)})
    assert r.status_code == 200, r.text
    return r.json()


def connect_google(c, net):
    c.get("/api/cal/oauth/google/start")
    r = c.tc.get(f"/api/cal/oauth/google/callback?code=x&state={net.state['state']}", follow_redirects=False)
    assert r.status_code == 302 and "oauth_error" not in r.headers["location"], r.headers["location"]
    src = c.get("/api/cal/sources").json()[0]
    s = c.put(f"/api/cal/sources/{src['id']}/calendars", {"selected": [GCAL, "hol"]}).json()
    return s, {x["remote_id"]: x["calendar_id"] for x in s["calendars"]}


def connect_dav(c):
    r = c.post("/api/cal/sources", {"kind": "caldav", "server": DAV, "username": "u", "password": "p"})
    assert r.status_code == 200, r.text
    s = c.put(f"/api/cal/sources/{r.json()['id']}/calendars", {"selected": [DAV + CAL_PATH]}).json()
    return s, s["calendars"][0]["calendar_id"]


def run_push(env, net):
    async def go():
        async with net.client() as client:
            return await push.push_once(env[2] / "t.db", client)
    return asyncio.run(go())


def run_mirror(env, net, sid):
    async def go():
        async with net.client() as client:
            await mirror.mirror_source(env[2] / "t.db", sid, client)
    asyncio.run(go())


def new_event(cid, ts=1000, **f):
    fields = {"calendar_id": cid, "title": "Lunch", "start": day(3), "end": day(4), "all_day": True, **f}
    return {"entity": "event", "id": uid(), "ts": ts, "fields": fields}


def edit(eid, ts, **f):
    return {"entity": "event", "id": eid, "ts": ts, "fields": f}


def row(conn, eid):
    return conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone()


def get_ev(c, eid):
    return next(e for e in csync(c)["events"] if e["id"] == eid)


def now_ms(delta_min=0):
    return int((datetime.now(UTC) + timedelta(minutes=delta_min)).timestamp() * 1000)


# --- writable flags and scope -------------------------------------------------------------


def test_google_writable_follows_access_role(ana, net):
    _, cids = connect_google(ana, net)
    cals = {c["id"]: c for c in csync(ana)["calendars"]}
    assert cals[cids[GCAL]]["writable"] is True and cals[cids["hol"]]["writable"] is False
    assert csync(ana, [new_event(cids["hol"])])["rejected"][0]["reason"] == "calendar is not writable"
    assert ana.get("/api/cal/sources").json()[0]["reconnect_to_edit"] is False


def test_readonly_grant_asks_to_reconnect(ana, net):
    net.google.scope = READONLY
    s, cids = connect_google(ana, net)
    assert s["reconnect_to_edit"] is True
    assert csync(ana, [new_event(cids[GCAL])])["rejected"][0]["reason"] == "calendar is not writable"
    net.google.scope = FULL  # connect again with the full scope
    connect_google(ana, net)
    assert ana.get("/api/cal/sources").json()[0]["reconnect_to_edit"] is False
    assert not csync(ana, [new_event(cids[GCAL])])["rejected"]


def test_scope_loaded_when_creds_lack_it(ana, net, env):
    net.google.scope = None  # exchange gives no scope: the mirror asks tokeninfo
    s, cids = connect_google(ana, net)
    net.google.scope = READONLY
    run_mirror(env, net, s["id"])
    assert ana.get("/api/cal/sources").json()[0]["reconnect_to_edit"] is True
    assert next(c for c in csync(ana)["calendars"] if c["id"] == cids[GCAL])["writable"] is False


def test_insufficient_scope_on_write_asks_to_reconnect(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    net.google.fail["POST"] = (403, '{"error": {"message": "Request had insufficient authentication scopes."}}')
    run_push(env, net)
    assert "Reconnect" in get_ev(ana, ch["id"])["sync_error"]
    assert ana.get("/api/cal/sources").json()[0]["reconnect_to_edit"] is True
    connect_google(ana, net)  # reconnecting retries the failed event
    assert get_ev(ana, ch["id"])["sync_error"] is None
    run_push(env, net)
    assert row(conn, ch["id"])["push"] is None and net.google.events[row(conn, ch["id"])["ext_id"]]


def test_caldav_writable_from_privileges(ana, net):
    net.dav.privs = "<d:privilege><d:read/></d:privilege>"
    _, cid = connect_dav(ana)
    assert next(c for c in csync(ana)["calendars"] if c["id"] == cid)["writable"] is False


# --- Google push -----------------------------------------------------------------------------


def test_google_create_update_delete(ana, net, env, conn):
    s, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL], title="Lunch")
    assert not csync(ana, [ch])["rejected"]
    assert row(conn, ch["id"])["push"] == "create"
    assert run_push(env, net) == 1
    ext = row(conn, ch["id"])["ext_id"]
    g = net.google.events[ext]
    assert g["summary"] == "Lunch" and g["start"]["date"] == day(3) and row(conn, ch["id"])["push"] is None
    run_mirror(env, net, s["id"])  # the mirror finds our event and keeps its id: no duplicate
    evs = [e for e in csync(ana)["events"] if e["calendar_id"] == cids[GCAL] and not e["deleted"]]
    assert [e["id"] for e in evs] == [ch["id"]]

    etag = g["etag"]
    csync(ana, [edit(ch["id"], now_ms(), title="Dinner", start=day(5), end=day(6))])
    assert row(conn, ch["id"])["push"] == "update"
    run_push(env, net)
    assert net.google.log[-1] == ("PATCH", ext, etag)
    assert net.google.events[ext]["summary"] == "Dinner" and net.google.events[ext]["start"]["date"] == day(5)

    csync(ana, [edit(ch["id"], now_ms(1), deleted=True)])
    run_push(env, net)
    assert net.google.log[-1][0] == "DELETE" and net.google.events[ext]["status"] == "cancelled"
    run_mirror(env, net, s["id"])
    assert get_ev(ana, ch["id"])["deleted"] is True and row(conn, ch["id"])["push"] is None


def test_google_lost_reply_does_not_duplicate(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    ext = row(conn, ch["id"])["ext_id"]
    net.google.put(ext, "Lunch", 3)  # the first POST got through but the reply was lost
    run_push(env, net)
    assert [m for m, *_ in net.google.log] == ["POST", "PATCH"]
    assert len(net.google.events) == 1 and row(conn, ch["id"])["push"] is None


def test_google_concurrent_syncs_of_one_create_make_one_event(ana, net, env, conn):
    """A phone sends the same queued create in parallel requests (page, service worker, retries)."""
    from concurrent.futures import ThreadPoolExecutor

    s, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL], title="Once")
    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda _: ana.post("/api/cal/sync", {"since": 0, "pull": True, "changes": [ch]}),
                                range(4)))
    assert all(r.status_code == 200 and not r.json()["rejected"] for r in replies), [r.text for r in replies]
    assert conn.execute("SELECT COUNT(*) FROM events WHERE title = 'Once'").fetchone()[0] == 1
    ext = row(conn, ch["id"])["ext_id"]
    assert ext == ch["id"].replace("-", "")  # derived from our id (base32hex), so a repeated insert is a 409

    async def two_pushers():  # the push loop and a second run at the same moment
        async with net.client() as client:
            return await asyncio.gather(push.push_once(env[2] / "t.db", client), push.push_once(env[2] / "t.db", client))
    assert sorted(asyncio.run(two_pushers())) == [0, 1]
    assert [m for m, *_ in net.google.log] == ["POST"]

    conn.execute("UPDATE events SET push = 'create' WHERE id = ?", (ch["id"],))  # pushed again (reply lost)
    conn.commit()
    run_push(env, net)
    assert [m for m, *_ in net.google.log] == ["POST", "POST", "PATCH"]  # 409, then the existing event is updated
    assert list(net.google.events) == [ext] and row(conn, ch["id"])["push"] is None
    run_mirror(env, net, s["id"])
    evs = [e for e in csync(ana)["events"] if e["calendar_id"] == cids[GCAL] and not e["deleted"]]
    assert [e["id"] for e in evs] == [ch["id"]]


def test_google_conflict_newer_side_wins(ana, net, env, conn):
    s, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    run_push(env, net)
    ext = row(conn, ch["id"])["ext_id"]
    # changed in Google after our (older) local edit: the remote version stays
    g = net.google.events[ext]
    g["summary"] = "Remote"
    net.google.stamp(g, datetime.now(UTC) + timedelta(minutes=5))
    csync(ana, [edit(ch["id"], now_ms(), title="Local old")])
    run_push(env, net)
    assert net.google.events[ext]["summary"] == "Remote"
    assert get_ev(ana, ch["id"])["title"] == "Remote" and row(conn, ch["id"])["push"] is None
    # changed in Google before our (newer) local edit: ours is written over it
    g["summary"] = "Remote 2"
    net.google.stamp(g, datetime.now(UTC) - timedelta(minutes=5))
    csync(ana, [edit(ch["id"], now_ms(10), title="Local new")])
    run_push(env, net)
    assert net.google.log[-2][2] is not None and net.google.log[-1] == ("PATCH", ext, None)  # forced
    assert net.google.events[ext]["summary"] == "Local new" and get_ev(ana, ch["id"])["title"] == "Local new"


def test_failure_sets_error_and_new_edit_retries(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    net.google.fail["POST"] = (400, '{"error": {"message": "Invalid start time."}}')
    cur = csync(ana)["cursor"]
    run_push(env, net)
    e = get_ev(ana, ch["id"])
    assert "Invalid start time" in e["sync_error"]
    assert any(x["id"] == ch["id"] for x in csync(ana, since=cur)["events"])  # the client hears about it
    n = len(net.google.log)
    run_push(env, net)
    assert len(net.google.log) == n  # no retry of a permanent failure
    csync(ana, [edit(ch["id"], now_ms(), title="Fixed")])
    assert get_ev(ana, ch["id"])["sync_error"] is None
    run_push(env, net)
    assert row(conn, ch["id"])["push"] is None and net.google.events[row(conn, ch["id"])["ext_id"]]["summary"] == "Fixed"


def test_transient_failure_backs_off(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    net.google.fail["POST"] = (503, "unavailable")
    run_push(env, net)
    r = row(conn, ch["id"])
    assert r["push"] == "create" and r["push_error"] is None and r["push_tries"] == 1 and r["push_next"] > now_ms()
    assert run_push(env, net) == 0  # not due yet
    conn.execute("UPDATE events SET push_next = 0 WHERE id = ?", (ch["id"],))
    conn.commit()
    run_push(env, net)
    assert row(conn, ch["id"])["push"] is None


def test_mirror_keeps_pending_change(ana, net, env, conn):
    s, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    run_mirror(env, net, s["id"])  # not pushed yet: the mirror must not delete it
    assert get_ev(ana, ch["id"])["deleted"] is False
    run_push(env, net)
    ext = row(conn, ch["id"])["ext_id"]
    csync(ana, [edit(ch["id"], now_ms(), title="Mine")])
    g = net.google.events[ext]
    g["summary"] = "Theirs"
    net.google.stamp(g)
    run_mirror(env, net, s["id"])
    assert get_ev(ana, ch["id"])["title"] == "Mine" and row(conn, ch["id"])["push"] == "update"


def _google_series(ana, net, env, n=3):
    """A daily all-day series s1 in Google from day(1), its instances s1_1.. mirrored; occurrences by date."""
    s, cids = connect_google(ana, net)
    cid = cids[GCAL]
    net.google.put("s1", "Daily", 1, recurrence=["RRULE:FREQ=DAILY;COUNT=10"])
    for i in range(1, n + 1):
        net.google.put(f"s1_{i}", "Daily", i, recurringEventId="s1", originalStartTime={"date": day(i)})
    run_mirror(env, net, s["id"])
    occ = sorted((e for e in csync(ana)["events"] if e["calendar_id"] == cid), key=lambda e: e["start"])
    assert len(occ) == n
    return s, cid, occ


def test_remote_series_and_limits(ana, net, env, conn):
    s, cid, occ = _google_series(ana, net, env, 2)
    assert "repeating" in csync(ana, [new_event(cid, repeat="w:1:mo")])["rejected"][0]["reason"]
    assert "repeating" in csync(ana, [edit(occ[0]["id"], now_ms(), repeat="d:2")])["rejected"][0]["reason"]
    assert "scope" in csync(ana, [edit(occ[0]["id"], now_ms(), scope="some")])["rejected"][0]["reason"]
    local = uid()
    csync(ana, [{"entity": "calendar", "id": local, "ts": 1, "fields": {"name": "Home"}}])
    assert "moved" in csync(ana, [edit(occ[0]["id"], now_ms(), calendar_id=local)])["rejected"][0]["reason"]


def test_google_occurrence_edit_and_delete_one(ana, net, env, conn):
    s, cid, occ = _google_series(ana, net, env)
    assert not csync(ana, [edit(occ[0]["id"], now_ms(), title="Just this")])["rejected"]
    assert row(conn, occ[1]["id"])["push"] is None  # the others are not touched
    run_push(env, net)
    assert net.google.bodies[-1][:2] == ("PATCH", "s1_1") and net.google.bodies[-1][2]["summary"] == "Just this"
    assert net.google.events["s1"]["summary"] == "Daily"
    csync(ana, [edit(occ[1]["id"], now_ms(1), deleted=True)])
    run_push(env, net)
    assert net.google.log[-1][:2] == ("DELETE", "s1_2") and net.google.events["s1"]["status"] == "confirmed"
    run_mirror(env, net, s["id"])
    got = {o["id"]: get_ev(ana, o["id"]) for o in occ}
    assert got[occ[0]["id"]]["title"] == "Just this" and got[occ[1]["id"]]["deleted"]
    assert got[occ[2]["id"]]["title"] == "Daily" and not got[occ[2]["id"]]["deleted"]


def test_google_occurrence_edit_following_and_all(ana, net, env, conn):
    s, cid, occ = _google_series(ana, net, env)
    # this and following, from the second: the master ends the day before, a new series starts
    assert not csync(ana, [edit(occ[1]["id"], now_ms(), title="Later", scope="following")])["rejected"]
    assert get_ev(ana, occ[2]["id"])["title"] == "Later" and get_ev(ana, occ[0]["id"])["title"] == "Daily"
    assert row(conn, occ[2]["id"])["push"] == "series" and row(conn, occ[1]["id"])["push"] == "update_following"
    run_push(env, net)
    patch, post = net.google.bodies[-2:]
    until = (datetime.strptime(day(2), "%Y-%m-%d") - timedelta(days=1)).strftime("%Y%m%d")
    assert patch[:2] == ("PATCH", "s1") and patch[2]["recurrence"] == [f"RRULE:FREQ=DAILY;UNTIL={until}"]
    assert post[0] == "POST" and post[2]["summary"] == "Later" and post[2]["recurrence"] == ["RRULE:FREQ=DAILY"]
    assert post[2]["start"]["date"] == day(2)
    assert all(row(conn, o["id"])["push"] is None for o in occ)
    assert len([b for b in net.google.bodies if b[0] == "POST"]) == 1

    # all: the master changes; a move of this occurrence by a day moves the master by a day
    net.google.bodies.clear()
    csync(ana, [edit(occ[0]["id"], now_ms(1), title="All", start=day(2), end=day(3), scope="all")])
    assert row(conn, occ[2]["id"])["dt_start"] == day(4)  # held siblings are shifted the same way
    run_push(env, net)
    assert net.google.bodies[-1][:2] == ("PATCH", "s1")
    body = net.google.bodies[-1][2]
    assert body["summary"] == "All" and body["start"]["date"] == day(2) and body["end"]["date"] == day(3)


def test_google_occurrence_delete_following_and_all(ana, net, env, conn):
    s, cid, occ = _google_series(ana, net, env)
    csync(ana, [edit(occ[1]["id"], now_ms(), deleted=True, scope="following")])
    assert get_ev(ana, occ[2]["id"])["deleted"] and not get_ev(ana, occ[0]["id"])["deleted"]
    run_push(env, net)
    assert net.google.bodies[-1][:2] == ("PATCH", "s1") and "UNTIL=" in net.google.bodies[-1][2]["recurrence"][0]
    assert not [b for b in net.google.bodies if b[0] == "POST"]
    csync(ana, [edit(occ[0]["id"], now_ms(1), deleted=True, scope="all")])
    run_push(env, net)
    assert net.google.log[-1] == ("DELETE", "s1", None)
    assert all(row(conn, o["id"])["push"] is None for o in occ)


DAV_SERIES = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:ser1
DTSTAMP:20260101T000000Z
DTSTART:{start}
DTEND:{end}
SUMMARY:Standup
RRULE:FREQ=DAILY;COUNT=10
END:VEVENT
END:VCALENDAR
"""


def _dav_series(ana, net, env):
    """A daily timed series (09:00-09:30 UTC from tomorrow) in one CalDAV resource; occurrences by date."""
    s, cid = connect_dav(ana)
    t0 = (datetime.now(UTC) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    path = f"{CAL_PATH}ser1.ics"
    net.dav.store(path, DAV_SERIES.format(start=t0.strftime("%Y%m%dT%H%M%SZ"),
                                          end=(t0 + timedelta(minutes=30)).strftime("%Y%m%dT%H%M%SZ")))
    run_mirror(env, net, s["id"])
    occ = sorted((e for e in csync(ana)["events"] if e["calendar_id"] == cid and not e["deleted"]),
                 key=lambda e: e["start"])
    assert len(occ) >= 3
    return s, cid, occ, path, t0


def _vevents(net, path):
    return list(icalendar.Calendar.from_ical(net.dav.objects[path][0]).walk("VEVENT"))


def test_caldav_occurrence_edit_and_delete_one(ana, net, env, conn):
    s, cid, occ, path, t0 = _dav_series(ana, net, env)
    csync(ana, [edit(occ[1]["id"], now_ms(), title="Moved", start=iso(t0 + timedelta(days=1, hours=1)),
                     end=iso(t0 + timedelta(days=1, hours=2)))])
    run_push(env, net)
    ves = _vevents(net, path)
    assert len(ves) == 2
    over = next(v for v in ves if "RECURRENCE-ID" in v)
    assert over["RECURRENCE-ID"].dt == t0 + timedelta(days=1) and str(over["SUMMARY"]) == "Moved"
    csync(ana, [edit(occ[2]["id"], now_ms(1), deleted=True)])
    run_push(env, net)
    master = next(v for v in _vevents(net, path) if "RECURRENCE-ID" not in v)
    assert [d.dt for d in master["EXDATE"].dts] == [t0 + timedelta(days=2)]
    run_mirror(env, net, s["id"])
    got = [get_ev(ana, o["id"]) for o in occ[:3]]
    assert got[0]["title"] == "Standup" and got[1]["title"] == "Moved" and got[2]["deleted"]
    assert got[1]["start"] == iso(t0 + timedelta(days=1, hours=1))


def test_caldav_occurrence_following_and_all(ana, net, env, conn):
    s, cid, occ, path, t0 = _dav_series(ana, net, env)
    csync(ana, [edit(occ[1]["id"], now_ms(), title="Later", scope="following")])
    run_push(env, net)
    master = _vevents(net, path)[0]
    assert master["RRULE"]["UNTIL"][0] == t0 + timedelta(days=1) - timedelta(seconds=1)
    assert "COUNT" not in master["RRULE"]
    new_paths = [p for p in net.dav.objects if p != path]
    assert len(new_paths) == 1
    new = _vevents(net, new_paths[0])[0]
    assert str(new["SUMMARY"]) == "Later" and new["DTSTART"].dt == t0 + timedelta(days=1)
    assert net.dav.log[-1] == ("PUT", new_paths[0], {"If-Match": None, "If-None-Match": "*"})
    run_mirror(env, net, s["id"])
    titles = sorted({e["title"] for e in csync(ana)["events"] if e["calendar_id"] == cid and not e["deleted"]})
    assert titles == ["Later", "Standup"]

    # all: the first series' master is edited and moved by half an hour
    first = next(e for e in csync(ana)["events"] if e["calendar_id"] == cid and not e["deleted"]
                 and e["title"] == "Standup")
    csync(ana, [edit(first["id"], now_ms(1), title="Early", start=iso(t0 - timedelta(minutes=30)),
                     end=iso(t0), scope="all")])
    run_push(env, net)
    master = _vevents(net, path)[0]
    assert str(master["SUMMARY"]) == "Early" and master["DTSTART"].dt == t0 - timedelta(minutes=30)
    first = next(e for e in csync(ana)["events"] if e["calendar_id"] == cid and not e["deleted"]
                 and e["title"] == "Early")  # moved occurrences have new ids
    csync(ana, [edit(first["id"], now_ms(2), deleted=True, scope="all")])
    run_push(env, net)
    assert path not in net.dav.objects and new_paths[0] in net.dav.objects


def test_move_between_local_and_remote_rejected(ana, net):
    _, cids = connect_google(ana, net)
    local = uid()
    csync(ana, [{"entity": "calendar", "id": local, "ts": 1, "fields": {"name": "Home"}}])
    ch = new_event(local)
    csync(ana, [ch])
    assert "moved" in csync(ana, [edit(ch["id"], now_ms(), calendar_id=cids[GCAL])])["rejected"][0]["reason"]


# --- CalDAV push ------------------------------------------------------------------------------


def test_caldav_create_update_delete(ana, net, env, conn):
    s, cid = connect_dav(ana)
    ch = new_event(cid, title="Lunch")
    assert not csync(ana, [ch])["rejected"]
    run_push(env, net)
    path = f"{CAL_PATH}{ch['id']}.ics"
    assert net.dav.log[-1] == ("PUT", path, {"If-Match": None, "If-None-Match": "*"})
    assert net.dav.summary(path) == "Lunch" and row(conn, ch["id"])["push"] is None
    run_mirror(env, net, s["id"])
    assert [e["id"] for e in csync(ana)["events"] if not e["deleted"]] == [ch["id"]]

    etag = net.dav.objects[path][1]
    csync(ana, [edit(ch["id"], now_ms(), title="Dinner")])
    run_push(env, net)
    assert net.dav.log[-1] == ("PUT", path, {"If-Match": etag, "If-None-Match": None})
    assert net.dav.summary(path) == "Dinner"

    csync(ana, [edit(ch["id"], now_ms(1), deleted=True)])
    run_push(env, net)
    assert net.dav.log[-1][0] == "DELETE" and path not in net.dav.objects
    run_mirror(env, net, s["id"])
    assert get_ev(ana, ch["id"])["deleted"] is True


def test_caldav_conflict_newer_side_wins(ana, net, env, conn):
    s, cid = connect_dav(ana)
    ch = new_event(cid)
    csync(ana, [ch])
    run_push(env, net)
    path = f"{CAL_PATH}{ch['id']}.ics"
    net.dav.edit(path, "Remote", datetime.now(UTC) + timedelta(minutes=5))
    csync(ana, [edit(ch["id"], now_ms(), title="Local old")])
    run_push(env, net)
    assert net.dav.summary(path) == "Remote" and get_ev(ana, ch["id"])["title"] == "Remote"
    net.dav.edit(path, "Remote 2", datetime.now(UTC) - timedelta(minutes=5))
    csync(ana, [edit(ch["id"], now_ms(10), title="Local new")])
    run_push(env, net)
    assert net.dav.summary(path) == "Local new" and row(conn, ch["id"])["push"] is None


def test_caldav_delete_conflict_keeps_newer_remote(ana, net, env, conn):
    s, cid = connect_dav(ana)
    ch = new_event(cid)
    csync(ana, [ch])
    run_push(env, net)
    path = f"{CAL_PATH}{ch['id']}.ics"
    net.dav.edit(path, "Remote", datetime.now(UTC) + timedelta(minutes=5))
    csync(ana, [edit(ch["id"], now_ms(), deleted=True)])
    run_push(env, net)
    assert path in net.dav.objects
    e = get_ev(ana, ch["id"])
    assert e["deleted"] is False and e["title"] == "Remote"


def test_undo_of_pushed_delete_restores_in_google(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    run_push(env, net)
    ext = row(conn, ch["id"])["ext_id"]
    csync(ana, [edit(ch["id"], now_ms(), deleted=True)])
    run_push(env, net)
    assert net.google.events[ext]["status"] == "cancelled"
    csync(ana, [edit(ch["id"], now_ms(1), deleted=False)])
    assert row(conn, ch["id"])["push"] == "create"
    run_push(env, net)
    assert net.google.events[ext]["status"] == "confirmed" and row(conn, ch["id"])["push"] is None


def test_delete_while_create_in_flight(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL])
    csync(ana, [ch])
    sent = dict(row(conn, ch["id"]))  # the pusher's snapshot
    csync(ana, [edit(ch["id"], now_ms(), deleted=True)])  # never pushed: the queued create is dropped
    assert row(conn, ch["id"])["push"] is None
    push._done(env[2] / "t.db", sent, {"id": sent["ext_id"], "etag": '"x"', "series": None})  # create came back
    assert row(conn, ch["id"])["push"] == "delete"


# --- Google: move between calendars of one account --------------------------------------------


def _two_cals(ana, net, env):
    s, _ = connect_google(ana, net)
    s = ana.put(f"/api/cal/sources/{s['id']}/calendars", {"selected": [GCAL, "hol", WORK]}).json()
    return s, {x["remote_id"]: x["calendar_id"] for x in s["calendars"]}


def test_google_move_to_other_calendar_of_account(ana, net, env, conn):
    s, cids = _two_cals(ana, net, env)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, s["id"])
    eid = f"{cids[GCAL]}:e1"
    ch = csync(ana, [edit(eid, now_ms(), calendar_id=cids[WORK], title="Plan B")])
    assert not ch["rejected"] and get_ev(ana, eid)["calendar_id"] == cids[WORK]
    assert json.loads(row(conn, eid)["remote"])["from_cal"] == GCAL
    run_mirror(env, net, s["id"])  # before the push: the pending move is left alone
    assert row(conn, eid)["calendar_id"] == cids[WORK] and row(conn, eid)["deleted"] == 0
    run_push(env, net)
    assert ("MOVE", "e1", f"{GCAL}>{WORK}") in net.google.log
    assert "e1" in net.google.work and "e1" not in net.google.events
    assert net.google.work["e1"]["summary"] == "Plan B"  # the other edit landed on the destination
    r = row(conn, eid)
    assert r["push"] is None and "from_cal" not in json.loads(r["remote"])
    run_mirror(env, net, s["id"])
    live = [e for e in csync(ana)["events"] if not e["deleted"]]
    assert [(e["id"], e["calendar_id"], e["title"]) for e in live] == [(eid, cids[WORK], "Plan B")]
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_google_move_back_before_push_is_no_move(ana, net, env, conn):
    s, cids = _two_cals(ana, net, env)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, s["id"])
    eid = f"{cids[GCAL]}:e1"
    csync(ana, [edit(eid, now_ms(), calendar_id=cids[WORK])])
    csync(ana, [edit(eid, now_ms(1), calendar_id=cids[GCAL])])
    run_push(env, net)
    assert not [x for x in net.google.log if x[0] == "MOVE"] and "e1" in net.google.events


def test_google_move_then_delete_before_push(ana, net, env, conn):
    s, cids = _two_cals(ana, net, env)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, s["id"])
    eid = f"{cids[GCAL]}:e1"
    csync(ana, [edit(eid, now_ms(), calendar_id=cids[WORK])])
    csync(ana, [edit(eid, now_ms(1), deleted=True)])
    run_push(env, net)
    assert net.google.events["e1"]["status"] == "cancelled"


def test_google_move_failure_keeps_event_and_retries(ana, net, env, conn):
    s, cids = _two_cals(ana, net, env)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, s["id"])
    eid = f"{cids[GCAL]}:e1"
    csync(ana, [edit(eid, now_ms(), calendar_id=cids[WORK])])
    net.google.fail["MOVE"] = (400, '{"error": {"message": "Cannot change the organizer"}}')
    run_push(env, net)
    assert row(conn, eid)["push_error"] and "e1" in net.google.events
    csync(ana, [edit(eid, now_ms(1), title="Plan C")])  # a new change tries again
    run_push(env, net)
    assert row(conn, eid)["push_error"] is None and net.google.work["e1"]["summary"] == "Plan C"


def test_google_move_rejections(ana, net, env, conn):
    s, cids = _two_cals(ana, net, env)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, s["id"])
    eid = f"{cids[GCAL]}:e1"
    assert "not writable" in csync(ana, [edit(eid, now_ms(), calendar_id=cids["hol"])])["rejected"][0]["reason"]
    dav, dcid = connect_dav(ana)
    assert "accounts" in csync(ana, [edit(eid, now_ms(), calendar_id=dcid)])["rejected"][0]["reason"]
    d = new_event(dcid)
    csync(ana, [d])
    assert "accounts" in csync(ana, [edit(d["id"], now_ms(), calendar_id=cids[GCAL])])["rejected"][0]["reason"]
    assert row(conn, eid)["calendar_id"] == cids[GCAL]


def test_google_move_series(ana, net, env, conn):
    s, cids = _two_cals(ana, net, env)
    cid = cids[GCAL]
    net.google.put("s1", "Daily", 1, recurrence=["RRULE:FREQ=DAILY;COUNT=10"])
    for i in (1, 2):
        net.google.put(f"s1_{i}", "Daily", i, recurringEventId="s1", originalStartTime={"date": day(i)})
    run_mirror(env, net, s["id"])
    occ = sorted((e for e in csync(ana)["events"] if e["calendar_id"] == cid), key=lambda e: e["start"])
    for sc in ("one", "following"):  # a single occurrence cannot change calendar
        assert "whole series" in csync(ana, [edit(occ[0]["id"], now_ms(), calendar_id=cids[WORK], scope=sc)])["rejected"][0]["reason"]
    assert csync(ana, [edit(occ[1]["id"], now_ms(1), calendar_id=cids[WORK], scope="all")])["rejected"] == []
    assert {get_ev(ana, o["id"])["calendar_id"] for o in occ} == {cids[WORK]}
    run_push(env, net)
    assert ("MOVE", "s1", f"{GCAL}>{WORK}") in net.google.log
    assert {"s1", "s1_1", "s1_2"} <= set(net.google.work) and not net.google.events
    run_mirror(env, net, s["id"])
    live = [e for e in csync(ana)["events"] if not e["deleted"]]
    assert len(live) == 2 and {e["calendar_id"] for e in live} == {cids[WORK]}
    assert all(row(conn, e["id"])["push"] is None for e in live)
