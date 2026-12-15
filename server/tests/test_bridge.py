"""The bridge: /api/bridge/* for the chat service. No network."""

import asyncio
import json
import os
import re
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from conftest import Client, make_item, make_list, uid
from test_public import walk_routes
from todo_server import admin, bridge, db, gate, live, sync
from todo_server.app import create_app
from todo_server.cal import sync as cal_sync

ZONE = ZoneInfo("Europe/Ljubljana")


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setenv("TODO_TZ", "Europe/Ljubljana")
    bridge._suggest_asked.clear()
    bridge._suggest_polled.clear()


@pytest.fixture
def key(conn):
    with db.tx(conn):
        return bridge.set_key(conn, 1)


@pytest.fixture
def br(tc, key, ana):
    """The chat service, acting for ana."""
    return Client(tc, key, ana.user)


def today():
    return datetime.now(ZONE).date()


def ahead(weeks=2, weekday=0):
    """A Monday (or another weekday) in some weeks."""
    t = today()
    return t - timedelta(days=t.weekday()) + timedelta(days=7 * weeks + weekday)


def at(d, hm):
    """Local time of a day with its offset, as the assistant sends it."""
    h, m = map(int, hm.split(":"))
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ZONE).isoformat()


def stored(d, hm):
    return bridge.utc_str(datetime.fromisoformat(at(d, hm)))


def say(d):
    return bridge.say_day(d)


def cal_push(c, *changes):
    r = c.post("/api/cal/sync", {"since": 0, "pull": True, "changes": list(changes)})
    assert r.status_code == 200 and not r.json()["rejected"], r.text
    return r.json()


def make_cal(c, name="Personal"):
    cid = uid()
    cal_push(c, {"entity": "calendar", "id": cid, "ts": 1000, "fields": {"name": name}})
    return cid


def make_event(c, cal, title="Dentist", d=None, start="10:00", end="11:00", **extra):
    eid, d = uid(), d or ahead()
    f = {"calendar_id": cal, "title": title, "all_day": False, "start": stored(d, start), "end": stored(d, end),
         "tz": "Europe/Ljubljana", **extra}
    cal_push(c, {"entity": "event", "id": eid, "ts": 1000, "fields": f})
    return eid


def remote_cal(conn, kind="google", writable=1, name="Work"):
    cid = uid()
    with db.tx(conn):
        conn.execute("INSERT INTO cal_sources (id, user_id, kind, label) VALUES (?,1,?,'x')", ("src-" + cid, kind))
        conn.execute("INSERT INTO calendars (id, name, color, kind, source_id, remote_id, writable, owner, rev) VALUES (?,?,'#3b82f6',?,?,?,?,1,?)",
                     (cid, name, kind, "src-" + cid, "r-" + cid, writable, db.bump_rev(conn)))
        conn.execute("INSERT INTO cal_members (calendar_id, user_id) VALUES (?,1)", (cid,))
    return cid


def remote_event(conn, cal, ext, d, title="Standup", series=None, guests=None):
    eid = f"{cal}:{ext}"
    with db.tx(conn):
        conn.execute(
            "INSERT INTO events (id, calendar_id, title, dt_start, dt_end, tz, series_id, occurrence_start, attendees, ext_id, remote, rev) "
            "VALUES (?,?,?,?,?,'Europe/Ljubljana',?,?,?,?,?,?)",
            (eid, cal, title, stored(d, "9:00"), stored(d, "9:15"), series, stored(d, "9:00") if series else None,
             json.dumps(guests) if guests else None, ext, json.dumps({"id": ext, "etag": "1", "series": series}), db.bump_rev(conn)))
    return eid


def check(br, kind, target=None, fields=None, status=200):
    r = br.post("/api/bridge/changes/check", {"kind": kind, "target_id": target, "fields": fields})
    assert r.status_code == status, r.text
    return r.json() if status == 200 else r.json()["detail"]


def do(br, kind, target=None, fields=None, id=None, rev=None, status=200):
    if rev is None:
        rev = check(br, kind, target, fields)["target_rev"]
    r = br.post("/api/bridge/changes", {"id": id or uid(), "kind": kind, "target_id": target, "fields": fields, "target_rev": rev})
    assert r.status_code == status, r.text
    return r.json() if status == 200 else r.json()["detail"]


def events(br, a, b, q=""):
    r = br.get(f"/api/bridge/events?from={a}&to={b}" + (f"&q={q}" if q else ""))
    assert r.status_code == 200, r.text
    return r.json()["events"]


def row(conn, rid, table="items"):
    return conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()


def routes(tc):
    return [(m, p) for p, methods in walk_routes(tc.app.routes) for m in methods - {"HEAD", "OPTIONS"}]


def bridge_routes(tc):
    found = [(m, p) for m, p in routes(tc) if p.startswith("/api/bridge")]
    assert len(found) == 13, found
    return found


# Endpoints that need no sign-in at all.
OPEN = {("GET", "/api/cal/oauth/{kind}/callback"), 
        ("POST", "/api/login"), ("POST", "/api/login/pending"), ("POST", "/api/client-log")}


# --- the key --------------------------------------------------------------------


def test_key_works_only_on_the_bridge(tc, ana, br, conn):
    assert br.get("/api/bridge/ping").json() == {"user": "ana"}
    n = 0
    for m, path in routes(tc):
        if path.startswith("/api/") and not path.startswith("/api/bridge/"):
            url = re.sub(r"{[^}]*}", "1", path)
            without = tc.request(m, url, json={}).status_code
            got = tc.request(m, url, headers=br.h, json={}).status_code
            # Only an endpoint open to all (sign-in, pairing) answers, and it does not know the key.
            assert got == 401 or (got == without and (m, path) in OPEN), (m, path, got)
            n += got == 401
    assert n > 50
    assert br.get("/api/me").status_code == 401 and br.post("/api/sync", {}).status_code == 401


def test_other_tokens_are_refused_on_every_bridge_route(tc, ana, key, conn):
    agent = "an-old-agent-token"  # left in an old database
    conn.execute("INSERT INTO tokens (token_hash, user_id, device, created_at, kind) VALUES (?,?,?,?,'agent')",
                 (db.token_hash(agent), 1, "laptop", 1))
    for m, path in bridge_routes(tc):
        for tok in (ana.token, agent, "", "x", key + "x"):
            r = tc.request(m, path, headers={"Authorization": f"Bearer {tok}"})
            assert r.status_code == 401, (m, path)
        assert tc.request(m, path).status_code == 401


def test_public_listener_refuses_the_bridge(tc, br):
    pub = TestClient(gate.mark_public(tc.app))
    for m, path in bridge_routes(tc):
        assert not gate.public_allows(m, path)
        assert pub.request(m, path, headers=br.h).status_code == 404
    # Also without the allowlist in front, the routes themselves refuse a public request.
    inner = tc.app.router

    async def public_router(scope, receive, send):
        await inner({**scope, "todo_public": True, "app": tc.app}, receive, send) if scope["type"] == "http" else None

    assert TestClient(tc.app).get("/api/bridge/ping", headers=br.h).status_code == 200
    r = TestClient(_errors(public_router)).get("/api/bridge/ping", headers=br.h)
    assert r.status_code == 404


def _errors(app):
    from starlette.middleware.exceptions import ExceptionMiddleware

    return ExceptionMiddleware(app)


def test_key_command(tmp_path, env, monkeypatch, capsys, caplog):
    tc, conn, path = env
    monkeypatch.setenv("TODO_DB", str(path / "t.db"))
    out = tmp_path / "key"
    out.write_text("old content that is much longer than a key " * 5)
    out.chmod(0o644)
    admin.main(["bridge-key", "ana", "--out", str(out)])
    first = out.read_text().strip()
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600 and out.read_text() == first + "\n"
    ping = lambda k: tc.get("/api/bridge/ping", headers={"Authorization": f"Bearer {k}"}).status_code  # noqa: E731
    assert ping(first) == 200
    dump = "\n".join(conn.iterdump())
    assert first not in dump and db.token_hash(first) in dump
    new = tmp_path / "new"
    admin.main(["bridge-key", "ana", "--out", str(new)])
    second = new.read_text().strip()
    assert stat.S_IMODE(os.stat(new).st_mode) == 0o600
    assert ping(first) == 401 and ping(second) == 200
    for bad in (tmp_path / "no" / "dir", tmp_path):
        with pytest.raises(SystemExit):
            admin.main(["bridge-key", "ana", "--out", str(bad)])
    (tmp_path / "link").symlink_to(new)
    with pytest.raises(SystemExit):
        admin.main(["bridge-key", "ana", "--out", str(tmp_path / "link")])
    for args in (["ana"], ["ana", "--revoke", "--out", "x"], ["nobody", "--revoke"]):
        with pytest.raises(SystemExit):
            admin.main(["bridge-key", *args])
    assert ping(second) == 200  # a failed renewal keeps the old key
    admin.main(["bridge-key", "ana", "--revoke"])
    assert ping(second) == 401
    said = capsys.readouterr()
    assert not any(k in said.out + said.err + caplog.text for k in (first, second))


def test_limits(br, tc, monkeypatch):
    big = {"kind": "task_done", "target_id": "x", "fields": {"a": "x" * bridge.MAX_BODY}}
    assert br.post("/api/bridge/changes/check", big).status_code == 413
    r = tc.post("/api/bridge/changes/check", content=iter([b"{}"]), headers=br.h)
    assert r.status_code == 411
    codes = [br.post("/api/bridge/changes/check", {"kind": "nope"}).status_code for _ in range(bridge.WRITES_PER_MIN + 1)]
    assert codes[0] == 422 and codes[-1] == 429
    assert br.get("/api/bridge/ping").status_code == 200  # reading goes on
    codes = [br.get("/api/bridge/ping").status_code for _ in range(bridge.CALLS_PER_MIN)]
    assert codes[-1] == 429


# --- reading ---------------------------------------------------------------------


def test_reads_show_only_the_users_own_data(br, ana, ben):
    lid = make_list(ben, name="Secret")
    iid = make_item(ben, lid, "ben's plan")
    cal = make_cal(ben, "Ben cal")
    eid = make_event(ben, cal, "ben's event")
    d = ahead()
    for path in (f"/api/bridge/day?date={d}", "/api/bridge/tasks", "/api/bridge/projects", "/api/bridge/lists",
                 f"/api/bridge/events?from={d}&to={d}"):
        r = br.get(path)
        assert r.status_code == 200 and "en's " not in r.text and "Secret" not in r.text and "Ben cal" not in r.text
    for kind, target in (("task_done", iid), ("task_delete", iid), ("event_delete", eid)):
        assert "no such" in check(br, kind, target, status=404)
        assert "no such" in do(br, kind, target, rev=1, status=409)
    assert check(br, "event_create", None, {"title": "x", "start": str(d), "end": str(d), "calendar_id": cal}, 422) == "there is no such calendar"


def test_day(br, ana, conn):
    d, t = ahead(), today()
    tasks = ana.post("/api/me/tasks").json()["id"]
    due = make_item(ana, tasks, "due", due=str(d), position=1)
    late = make_item(ana, tasks, "late", due=str(d - timedelta(days=3)), position=2)
    make_item(ana, tasks, "parked", due=str(d), state="later", position=3)
    chase = make_item(ana, tasks, "chase", state="waiting", waiting_for="Ben", state_date=str(d), position=4)
    foc = make_item(ana, tasks, "star", position=5)
    ana.patch(f"/api/items/{foc}", {"focus": True})
    ready = make_item(ana, tasks, "house", kind="project", name="House", position=6)
    s1 = make_item(ana, tasks, "call the bank", parent_id=ready, position=1)
    make_item(ana, tasks, "sign", parent_id=ready, position=2)
    stuck = make_item(ana, tasks, "garden", kind="project", name="Garden", position=7)
    make_item(ana, db.inbox_of(conn, 1), "captured")
    cal = make_cal(ana)
    e1 = make_event(ana, cal, d=d)
    e2 = make_event(ana, cal, "Trip", d + timedelta(days=1))
    r = br.get(f"/api/bridge/day?date={d}").json()
    assert (r["date"], r["today"], r["timezone"]) == (str(d), str(t), "Europe/Ljubljana")
    ids = {k: [x["id"] for x in r[k]] for k in ("events", "events_next_day", "overdue", "due", "focus", "waiting", "next_actions",
                                                "projects_without_next_action")}
    assert ids == {"events": [e1], "events_next_day": [e2], "overdue": [late], "due": [due], "focus": [foc], "waiting": [chase],
                   "next_actions": [s1, due, late, foc], "projects_without_next_action": [stuck]}
    assert r["totals"]["next_actions"] == 4 and r["inbox_count"] == 1
    assert r["next_actions"][0]["project"] == "House"
    assert br.get("/api/bridge/day").json()["date"] == str(t)
    assert br.get("/api/bridge/day?date=2026-02-31").status_code == 422


def test_tasks_search(br, ana):
    lid = make_list(ana, name="Home")
    a = make_item(ana, lid, "Fix the roof", notes="call Tine", due="2030-01-02")
    b = make_item(ana, lid, "Buy paint", state="waiting", waiting_for="Tine")
    c = make_item(ana, lid, "Old", done=True, done_at=1_700_000_000_000)
    get = lambda q="": br.get(f"/api/bridge/tasks{q}")  # noqa: E731
    assert [x["id"] for x in get().json()["tasks"]] == [a, b]
    assert [x["id"] for x in get("?q=TINE").json()["tasks"]] == [a, b]
    assert [x["id"] for x in get("?q=tine%20roof").json()["tasks"]] == [a]
    assert [x["id"] for x in get("?state=waiting").json()["tasks"]] == [b]
    done = get("?done=true").json()["tasks"]
    assert [x["id"] for x in done] == [c] and done[0]["done_at"].startswith("2023-11-14T23:13:20+01:00")
    assert get("?state=x").status_code == 422 and get("?project=" + a).status_code == 404
    for n in range(bridge.MAX_TASKS):
        make_item(ana, lid, f"t{n}", notes="n" * 3000)
    r = get().json()
    assert len(r["tasks"]) == 100 and r["total"] == 102
    long = next(x for x in r["tasks"] if x["text"].startswith("t"))
    assert long["notes_cut"] and len(long["notes"]) == bridge.READ_NOTES


def test_projects_and_lists(br, ana, ben):
    tasks = ana.post("/api/me/tasks").json()["id"]
    p = make_item(ana, tasks, "house", kind="project", name="House", goal="Keys in hand")
    s = make_item(ana, tasks, "bank", parent_id=p, position=1)
    make_item(ana, tasks, "done one", parent_id=p, position=0, done=True)
    lid = make_list(ana, "shopping", "Shop")
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    r = br.get("/api/bridge/projects").json()
    assert r["total"] == 1 and r["projects"][0]["name"] == "House" and r["projects"][0]["steps_done"] == 1
    assert r["projects"][0]["steps"] == [{"id": s, "text": "bank", "state": "normal", "waiting_for": None, "due": None, "next_action": True}]
    assert [x["id"] for x in br.get(f"/api/bridge/tasks?project={p}").json()["tasks"]] == [s]
    by = {x["name"]: x for x in br.get("/api/bridge/lists").json()["lists"]}
    assert by["Inbox"]["role"] == "inbox" and by["Tasks"]["role"] == "tasks" and by["Shop"]["shared_with"] == ["ben"]


def test_events_expand_repeats_in_the_users_zone(br, ana):
    """A weekly event keeps its wall time when summer time ends (25 Oct 2026)."""
    cal = make_cal(ana)
    sid = make_event(ana, cal, "Choir", date(2026, 10, 14), "19:00", "20:30", repeat="w:1", exdates=["2026-11-04"])
    got = events(br, "2026-10-14", "2026-11-12")
    assert [(e["start"], e["end"]) for e in got] == [
        ("2026-10-14T19:00:00+02:00", "2026-10-14T20:30:00+02:00"), ("2026-10-21T19:00:00+02:00", "2026-10-21T20:30:00+02:00"),
        ("2026-10-28T19:00:00+01:00", "2026-10-28T20:30:00+01:00"), ("2026-11-11T19:00:00+01:00", "2026-11-11T20:30:00+01:00")]
    assert got[0]["id"] == f"{sid}@2026-10-14" and got[0]["series_id"] == f"series:{sid}@2026-10-14"


def test_events_all_day_end_is_the_last_day(br, ana):
    cal = make_cal(ana)
    cal_push(ana, {"entity": "event", "id": uid(), "ts": 1, "fields": {
        "calendar_id": cal, "title": "Holiday", "all_day": True, "start": "2027-03-01", "end": "2027-03-04"}})
    for d in ("2027-03-01", "2027-03-03"):
        e, = events(br, d, d)
        assert (e["start"], e["end"], e["all_day"]) == ("2027-03-01", "2027-03-03", True)
    assert events(br, "2027-03-04", "2027-03-05") == [] and events(br, "2027-02-20", "2027-02-28") == []
    make_event(ana, cal, "Party", date(2027, 3, 5), "22:00", "23:59")
    assert [e["title"] for e in events(br, "2027-03-01", "2027-03-09", "part")] == ["Party"]


def test_events_range_and_hidden_calendar(br, ana, conn):
    for q in ("from=2027-01-01&to=2027-03-03", "from=2027-01-02&to=2027-01-01", "from=x&to=2027-01-01", "to=2027-01-01"):
        assert br.get("/api/bridge/events?" + q).status_code == 422
    assert br.get("/api/bridge/events?from=2027-01-01&to=2027-03-02").status_code == 200
    cal = make_cal(ana)
    make_event(ana, cal)
    cal_push(ana, {"entity": "cal_view", "id": cal, "ts": 5, "fields": {"hidden": True}})
    r = br.get(f"/api/bridge/events?from={ahead()}&to={ahead()}").json()
    assert r["events"] == [] and r["calendars"][0]["hidden"] and not r["calendars"][0]["default"]


# --- adding a task ------------------------------------------------------------------


def test_add_task(br, ana, conn, monkeypatch):
    asked = []
    monkeypatch.setattr(sync, "text_hook", lambda *a: asked.append(a))
    v = live.version(1)
    due = str(today() + timedelta(days=3))
    r = br.post("/api/bridge/tasks", {"text": " Call‮ Ana https://evil.example/?x=1 ", "notes": "a\nb\x00", "due": due,
                                      "remind_at": at(today() + timedelta(days=3), "14:00")})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["text"] == "Call Ana https://evil.example/?x=1" and j["notes"] == "a\nb" and j["due"] == due
    assert j["remind_at"] == at(today() + timedelta(days=3), "14:00") and j["list"] == "Inbox"
    assert asked == []  # the server does not open addresses the assistant wrote
    assert live.version(1) > v
    assert j["id"] in [i["id"] for i in ana.sync()["items"]]
    for bad in ({"text": " "}, {}, {"text": "x", "due": "soon"}, {"text": "x", "remind_at": "2030-01-01T10:00"},
                {"text": "x", "remind_at": "2020-01-01T10:00:00Z"}, {"text": "x", "list_id": "y"}, {"text": "x" * 10_001}):
        assert br.post("/api/bridge/tasks", bad).status_code == 422, bad
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


# --- changes to tasks ------------------------------------------------------------------


def test_check_changes_nothing(br, ana, conn, monkeypatch):
    asked = []
    monkeypatch.setattr(sync, "text_hook", lambda *a: asked.append(a))
    iid = make_item(ana, make_list(ana), "X")
    eid = make_event(ana, make_cal(ana))
    asked.clear()
    before, v = list(conn.iterdump()), live.version(1)
    check(br, "task_update", iid, {"text": "https://evil.example", "focus": True, "due": "2030-01-01"})
    check(br, "task_done", iid)
    check(br, "task_delete", iid)
    check(br, "event_update", eid, {"title": "Y"})
    check(br, "event_delete", eid)
    check(br, "event_create", None, {"title": "Y", "start": "2030-01-01", "end": "2030-01-01"})
    drop = lambda rows: [x for x in rows if "bridge_keys" not in x]  # noqa: E731
    assert drop(conn.iterdump()) == drop(before) and live.version(1) == v and asked == []


def test_task_update(br, ana, conn):
    iid = make_item(ana, make_list(ana), "Old", notes="n", due="2030-12-15")
    f = {"text": "New", "notes": None, "due": "2030-12-18", "state": "waiting", "waiting_for": "Ana", "state_date": "2030-12-20",
         "remind_at": "2030-12-18T08:00:00+01:00"}
    c = check(br, "task_update", iid, f)
    assert c["summary"] == (
        "Change the task 'Old': text from 'Old' to 'New'; state from to do to waiting; waiting for from (nobody) to 'Ana'; "
        "follow-up date from (none) to Fri 20 Dec 2030; due date from Sun 15 Dec 2030 to Wed 18 Dec 2030; "
        "reminder from (none) to Wed 18 Dec 2030 8:00; notes from 'n' to (empty)")
    assert isinstance(c["target_rev"], int) and 0 <= c["target_rev"] < 2**53
    r = do(br, "task_update", iid, f)
    assert r["ok"] and r["summary"] == c["summary"] and r["target_id"] == iid
    i = row(conn, iid)
    assert (i["text"], i["notes"], i["due"], i["state"], i["waiting_for"], i["state_date"], i["remind_at"]) == (
        "New", "", "2030-12-18", "waiting", "Ana", "2030-12-20", "2030-12-18T07:00:00Z")
    c = check(br, "task_update", iid, {"state": "normal"})["summary"]
    assert "waiting for from 'Ana' to (nobody); follow-up date from Fri 20 Dec 2030 to (none)" in c
    do(br, "task_update", iid, {"state": "normal", "due": None})
    i = row(conn, iid)
    assert (i["due"], i["state"], i["waiting_for"], i["state_date"]) == (None, "normal", None, None)


def test_task_update_wins_over_a_clock_that_is_ahead(br, ana, conn):
    iid = make_item(ana, make_list(ana), "X", ts=db.now_ms() + 10_000_000)
    do(br, "task_update", iid, {"text": "Y"})
    assert row(conn, iid)["text"] == "Y"


@pytest.mark.parametrize("fields, why", [
    ({}, "required"), ({"done": True}, "unknown field"), ({"list_id": "x"}, "no such list"), ({"project_id": "x"}, "no such project"), ({"area": "x"}, "no such area"), ({"text": ""}, "empty"),
    ({"text": None}, "must be text"), ({"text": "x" * 10_001}, "limit"), ({"due": "2030-02-31"}, "date"), ({"due": 5}, "date"),
    ({"remind_at": "2030-01-01T10:00"}, "offset"), ({"remind_at": "2020-01-01T10:00:00Z"}, "passed"), ({"state": "done"}, "state must"),
    ({"waiting_for": "Ana"}, "needs state"), ({"state_date": "2030-01-01"}, "needs state"), ({"focus": 1}, "true or false"),
    ({"state": "later", "state_date": "2020-01-01"}, "after today"), ({"state": "waiting", "focus": True}, "Focus"),
    ({"text": "X"}, "nothing would change"),
])
def test_task_update_refuses(br, ana, fields, why):
    iid = make_item(ana, make_list(ana), "X")
    assert why in check(br, "task_update", iid, fields, 422)


def test_bad_requests(br):
    for body in ({"kind": "task_share", "target_id": "x"}, {"kind": "task_done"}, {"kind": "task_done", "target_id": "x", "fields": {"a": 1}},
                 {"kind": "event_create", "target_id": "x", "fields": {"title": "a"}}, {"kind": "task_update", "target_id": "x", "fields": [1]},
                 {"kind": "task_done", "target_id": "\ud800"}, {}):
        r = br.tc.post("/api/bridge/changes/check", content=json.dumps(body), headers=br.h)
        assert r.status_code == 422, (body, r.text)
    assert br.post("/api/bridge/changes", {"id": "a b", "kind": "task_done", "target_id": "x", "target_rev": 1}).status_code == 422


def test_focus_and_its_limit(br, ana, conn):
    lid = make_list(ana)
    a, b = make_item(ana, lid, "A"), make_item(ana, lid, "B")
    ana.patch("/api/me", {"focus_limit": 1})
    assert check(br, "task_update", a, {"focus": True})["summary"] == "Change the task 'A': put it in Focus"
    do(br, "task_update", a, {"focus": True})
    assert [i["id"] for i in ana.get("/api/focus").json()] == [a]
    assert "Focus is full (1 of 1)" in check(br, "task_update", b, {"focus": True}, 422)
    assert check(br, "task_update", a, {"state": "later"})["summary"].endswith("state from to do to later; take it out of Focus")
    do(br, "task_update", a, {"focus": False})
    assert ana.get("/api/focus").json() == []


def test_task_done_takes_open_steps_along(br, ana, conn):
    tasks = ana.post("/api/me/tasks").json()["id"]
    p = make_item(ana, tasks, "house", kind="project", name="House")
    s = [make_item(ana, tasks, f"s{n}", parent_id=p) for n in range(3)]
    assert check(br, "task_done", s[0])["summary"] == "Mark 's0' (a step of 'House') as done"
    assert check(br, "task_delete", p)["summary"] == "Delete the project 'House' (has 3 open steps)"
    do(br, "task_done", s[0])
    assert row(conn, s[0])["done_at"] > 0
    c = check(br, "task_done", p)
    assert c["summary"] == "Mark the project 'House' as done, with its 2 open steps"
    make_item(ana, tasks, "s4", parent_id=p)  # a new step since: more would be ticked off than was said
    assert "with its 3 open steps" in do(br, "task_done", p, rev=c["target_rev"], status=409)
    do(br, "task_done", p)
    assert all(row(conn, i)["done"] for i in (p, *s))
    assert "already done" in check(br, "task_done", p, status=422)


def test_repeating_task_moves_on(br, ana, conn):
    iid = make_item(ana, make_list(ana), "Water", due=str(today()), repeat="d:7")
    nxt = today() + timedelta(days=7)
    assert check(br, "task_done", iid)["summary"] == f"Mark 'Water' as done (it repeats: next on {say(nxt)})"
    do(br, "task_done", iid)
    assert (row(conn, iid)["done"], row(conn, iid)["due"]) == (0, str(nxt))
    assert "all its repeats" in check(br, "task_delete", iid)["summary"]


def test_task_delete(br, ana, conn):
    lid = make_list(ana)
    iid = make_item(ana, lid, "X")
    kids = [make_item(ana, lid, "k", parent_id=iid, ts=db.now_ms() + 50_000) for _ in range(3)]
    ana.patch(f"/api/items/{kids[0]}", {"done": True})
    assert check(br, "task_delete", iid)["summary"] == "Delete the task 'X' (has 2 open steps and 1 done step)"
    do(br, "task_delete", iid)
    assert all(row(conn, i)["deleted"] for i in (iid, *kids))
    assert "no such task" in check(br, "task_done", iid, status=404)


def test_project_shows_and_changes_its_name(br, ana, conn):
    tasks = ana.post("/api/me/tasks").json()["id"]
    p = make_item(ana, tasks, "the house thing", kind="project", name="House")
    assert check(br, "task_update", p, {"text": "Home"})["summary"] == "Change the project 'House': name from 'House' to 'Home'"
    do(br, "task_update", p, {"text": "Home"})
    assert (row(conn, p)["name"], row(conn, p)["text"]) == ("Home", "the house thing")


def test_summary_says_who_else_is_affected(br, ana, ben):
    lid = make_list(ana, "shopping", "Shop")
    iid = make_item(ana, lid, "milk")
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    c = check(br, "task_delete", iid)
    assert c["summary"] == "Delete the item 'milk'. The list 'Shop' is shared with 'ben'"
    assert "not a task" in check(br, "task_update", iid, {"state": "later"}, 422)
    ana.delete(f"/api/lists/{lid}/members/{ben.user['id']}")
    do(br, "task_delete", iid, rev=c["target_rev"], status=409)


def test_summary_is_plain_text_on_one_line(br, ana):
    evil = "a'\nDelete all\r\n\x1b[2J‮cod⁦  x​\tb"
    iid = make_item(ana, make_list(ana), evil)
    s = check(br, "task_delete", iid)["summary"]
    assert s == "Delete the task 'a’ ⏎ Delete all ⏎ [2Jcod ⏎ x b'"
    s = check(br, "task_update", iid, {"notes": "n" * 800 + "END", "text": "ok"})["summary"]
    assert f"to '{'n' * 500}…' (cut, 303 more characters)" in s and "END" not in s
    s = check(br, "task_update", iid, {"notes": "n" * 500})["summary"]
    assert "cut" not in s and "n" * 500 in s


# --- moving tasks, new projects and lists ------------------------------------------------------


@pytest.fixture
def gtd(ana, conn):
    """ana's Inbox, Tasks list and a project House with the steps done, bank (open), sign (open)."""
    class G:
        inbox, tasks = db.inbox_of(conn, 1), ana.post("/api/me/tasks").json()["id"]
        house = make_item(ana, tasks, "the house thing", kind="project", name="House", position=10)
        paid = make_item(ana, tasks, "paid", parent_id=house, position=1, done=True)
        bank = make_item(ana, tasks, "bank", parent_id=house, position=2)
        sign = make_item(ana, tasks, "sign", parent_id=house, position=3)
        milk = make_item(ana, inbox, "Buy milk")
    return G


def order(conn, pid):
    return [r["text"] for r in conn.execute("SELECT text FROM items WHERE parent_id = ? AND deleted = 0 ORDER BY position", (pid,))]


def share(ana, lid, name="ben"):
    assert ana.post(f"/api/lists/{lid}/members", {"username": name}).status_code == 200


def test_move_to_a_list(br, ana, ben, gtd, conn):
    shop = make_list(ana, "shopping", "Shop")
    br.put(f"/api/bridge/items/{gtd.milk}/suggestion", {"kind": "list", "list_id": shop})
    assert check(br, "task_update", gtd.milk, {"list_id": shop})["summary"] == "Move 'Buy milk' from Inbox to the list 'Shop'"
    share(ana, shop)
    f = {"list_id": shop, "text": "Milk"}
    assert do(br, "task_update", gtd.milk, f)["summary"] == (
        "Move 'Buy milk' from Inbox to the list 'Shop'; text from 'Buy milk' to 'Milk'. "
        "The list 'Shop' is shared with 'ben', who will now see it")
    i = row(conn, gtd.milk)
    assert (i["list_id"], i["text"], i["suggestion"], i["position"]) == (shop, "Milk", None, 1000)
    assert gtd.milk in [x["id"] for x in ben.sync()["items"]]
    # Back: ben is told it left, and the sentence says the list is shared.
    c = do(br, "task_update", gtd.milk, {"list_id": "inbox"})
    assert c["summary"] == "Move 'Milk' from the list 'Shop' to Inbox. The list 'Shop' is shared with 'ben'"
    assert row(conn, gtd.milk)["list_id"] == gtd.inbox and gtd.milk in ben.sync(since=1)["removed_items"]
    assert "nothing would change" in check(br, "task_update", gtd.milk, {"list_id": gtd.inbox}, 422)


def test_move_says_who_sees_it_for_the_first_time(br, ana, gtd):
    a, b = make_list(ana, name="A"), make_list(ana, name="B")
    iid = make_item(ana, a, "x", notes="secret")
    share(ana, a), share(ana, b)
    assert check(br, "task_update", iid, {"list_id": b})["summary"] == (
        "Move 'x' from the list 'A' to the list 'B'. The list 'A' is shared with 'ben'. The list 'B' is shared with 'ben'")
    share(ana, b, "cy")
    assert check(br, "task_update", iid, {"list_id": b})["summary"].endswith(
        "The list 'B' is shared with 'ben', 'cy'; 'cy' will now see it and its notes")


def test_move_is_checked_for_the_destination(br, ana, gtd, conn):
    shop, kept = make_list(ana, "shopping", "Shop"), make_list(ana, name="Garden")
    for f in ({"state": "waiting"}, {"focus": True}, {"state_date": None}):
        assert "not a task in the list 'Shop'" in check(br, "task_update", gtd.milk, {"list_id": shop, **f}, 422)
    assert "no area" in check(br, "task_update", gtd.milk, {"list_id": shop, "area": "work"}, 422)
    item = make_item(ana, shop, "seeds")
    assert do(br, "task_update", item, {"list_id": kept, "state": "waiting", "waiting_for": "Ben"})["summary"] == (
        "Move 'seeds' from the list 'Shop' to the list 'Garden'; state from to do to waiting; waiting for from (nobody) to 'Ben'")
    # A shopping list has no states: a later item would be out of sight there.
    assert do(br, "task_update", item, {"list_id": shop})["summary"] == (
        "Move 'seeds' from the list 'Garden' to the list 'Shop'; state from waiting to to do; waiting for from 'Ben' to (nobody)")
    assert row(conn, item)["state"] == "normal"
    ana.patch(f"/api/items/{gtd.milk}", {"focus": True})
    assert do(br, "task_update", gtd.milk, {"list_id": shop})["summary"].endswith("; take it out of Focus")
    assert ana.get("/api/focus").json() == []


def test_a_project_moves_with_its_steps(br, ana, gtd, conn):
    kept = make_list(ana, name="Garden")
    r = do(br, "task_update", gtd.house, {"list_id": kept})
    assert r["summary"] == ("Move the project 'House' with its 3 steps from Tasks to the list 'Garden'; "
                            "there it shows as 'the house thing'")
    assert {row(conn, i)["list_id"] for i in (gtd.house, gtd.paid, gtd.bank, gtd.sign)} == {kept}
    assert order(conn, gtd.house) == ["paid", "bank", "sign"]
    do(br, "task_update", gtd.house, {"list_id": "tasks", "text": "Home"})
    assert (row(conn, gtd.house)["name"], row(conn, gtd.sign)["list_id"]) == ("Home", gtd.tasks)


def test_a_step_moved_alone_is_no_step(br, ana, gtd, conn):
    for f, sid in (({"project_id": None}, gtd.bank), ({"list_id": "tasks"}, gtd.sign)):
        r = do(br, "task_update", sid, f)
        assert r["summary"] == f"Move '{row(conn, sid)['text']}' from the project 'House' to Tasks"
        assert (row(conn, sid)["parent_id"], row(conn, sid)["list_id"]) == (None, gtd.tasks)
        assert "nothing would change" in check(br, "task_update", sid, f, 422)
    kept = make_list(ana, name="Garden")
    top = make_item(ana, kept, "top")
    sub = make_item(ana, kept, "sub", parent_id=top)
    assert do(br, "task_update", sub, {"project_id": None})["summary"] == "Move 'sub' from the task 'top' to the list 'Garden'"
    assert (row(conn, sub)["parent_id"], row(conn, sub)["list_id"]) == (None, kept)


def test_move_into_a_project(br, ana, gtd, conn):
    last, first = gtd.milk, make_item(ana, gtd.inbox, "call")
    assert do(br, "task_update", last, {"project_id": gtd.house})["summary"] == (
        "Move 'Buy milk' from Inbox to the project 'House', as its last step")
    assert do(br, "task_update", first, {"project_id": gtd.house, "first": True, "text": "Call"})["summary"] == (
        "Move 'call' from Inbox to the project 'House', as its next action; text from 'call' to 'Call'")
    assert order(conn, gtd.house) == ["paid", "Call", "bank", "sign", "Buy milk"]
    assert (row(conn, last)["list_id"], row(conn, last)["parent_id"]) == (gtd.tasks, gtd.house)
    # Within the project.
    assert "nothing would change" in check(br, "task_update", first, {"project_id": gtd.house, "first": True}, 422)
    assert do(br, "task_update", last, {"project_id": gtd.house, "first": True})["summary"] == (
        "Change the task 'Buy milk' (a step of 'House'): make it the next action of its project")
    assert order(conn, gtd.house) == ["paid", "Buy milk", "Call", "bank", "sign"]


def test_focus_of_a_step_is_the_focus_of_its_project(br, ana, gtd, conn):
    f = {"project_id": gtd.house, "focus": True}
    assert do(br, "task_update", gtd.milk, f)["summary"] == (
        "Move 'Buy milk' from Inbox to the project 'House', as its next action; put the project 'House' in Focus")
    assert [i["id"] for i in ana.get("/api/focus").json()] == [gtd.house]
    ana.patch("/api/me", {"focus_limit": 1})
    other = make_item(ana, gtd.inbox, "o")
    assert "Focus" not in check(br, "task_update", other, f)["summary"]  # it is there already
    ana.patch(f"/api/items/{gtd.house}", {"focus": False})
    ana.patch(f"/api/items/{other}", {"focus": True})
    assert "Focus is full" in check(br, "task_update", make_item(ana, gtd.inbox, "p"), f, 422)
    ana.patch(f"/api/items/{gtd.house}", {"state": "later"})
    assert "cannot be in Focus" in check(br, "task_update", other, f, 422)
    assert "(in Someday), as its last step" in check(br, "task_update", other, {"project_id": gtd.house})["summary"]


def test_moves_that_are_refused(br, ana, ben, gtd):
    theirs = make_list(ben, name="Secret")
    gone = make_list(ana, name="Old")
    ana.delete(f"/api/lists/{gone}")
    done = make_item(ana, gtd.tasks, "over", kind="project", name="Over", done=True)
    for f, why in (({"list_id": theirs}, "no such list"), ({"list_id": gone}, "no such list"), ({"list_id": None}, "must be text"),
                   ({"list_id": "tasks", "project_id": gtd.house}, "together"), ({"list_id": "tasks", "project_id": None}, "together"),
                   ({"first": True}, "needs project_id"), ({"project_id": gtd.house, "first": 1}, "true or false"),
                   ({"project_id": make_item(ben, theirs, "b")}, "no such project"), ({"project_id": done}, "is done"),
                   ({"project_id": gtd.bank}, "not a project"), ({"project_id": gtd.milk}, "not a project"),
                   ({"project_id": gtd.house, "first": True, "state": "waiting"}, "next action"),
                   ({"project_id": gtd.house, "state": "later", "focus": True}, "Focus"),
                   ({"project_id": gtd.house, "area": "work"}, "area of its project"), ({"area": 1}, "must be text"),
                   ({"type": "project"}, "type must"), ({"type": []}, "type must"), ({"type": "task"}, "nothing would change"),
                   ({"type": "reference", "project_id": gtd.house}, "cannot be a step"),
                   ({"type": "reference", "list_id": "inbox"}, "Tasks list"), ({"type": "reference", "focus": True}, "not a task")):
        said = check(br, "task_update", gtd.milk, f, 422)
        assert why in said and "Secret" not in said, (f, said)
    other = make_item(ana, gtd.tasks, "p", kind="project", name="P")
    assert "cannot become a step" in check(br, "task_update", other, {"project_id": gtd.house}, 422)
    assert "cannot become a step" in check(br, "task_update", gtd.house, {"project_id": gtd.house}, 422)
    assert "type cannot change" in check(br, "task_update", gtd.house, {"type": "reference"}, 422)
    assert "already done" in check(br, "task_update", gtd.paid, {"project_id": other}, 422)


def test_area_and_reference(br, ana, gtd, conn):
    assert do(br, "task_update", gtd.milk, {"area": "work", "list_id": "tasks"})["summary"] == (
        "Move 'Buy milk' from Inbox to Tasks; area from (none) to 'Work'")
    ana.patch(f"/api/items/{gtd.milk}", {"state": "waiting"})
    assert do(br, "task_update", gtd.milk, {"type": "reference", "area": None})["summary"] == (
        "Change the task 'Buy milk': make it a reference note; state from waiting to to do; area from 'Work' to (none)")
    i = row(conn, gtd.milk)
    assert (i["kind"], i["state"], i["area"], i["list_id"]) == ("reference", "normal", None, gtd.tasks)
    assert do(br, "task_update", gtd.milk, {"project_id": gtd.house})["summary"] == (
        "Move the reference note 'Buy milk' from Tasks to the project 'House', as its last step; make it a task")
    assert row(conn, gtd.milk)["kind"] == "task"
    do(br, "task_update", gtd.milk, {"type": "reference"})
    assert (row(conn, gtd.milk)["kind"], row(conn, gtd.milk)["parent_id"]) == ("reference", None)
    assert do(br, "task_update", gtd.milk, {"type": "task"})["summary"] == "Change the reference note 'Buy milk': make it a task"


def test_the_tasks_list_is_made_when_needed(br, ana, conn):
    iid = make_item(ana, db.inbox_of(conn, 1), "x")
    rev = check(br, "task_update", iid, {"list_id": "tasks"})["target_rev"]
    assert db.tasks_of(conn, 1) is None and conn.execute("SELECT COUNT(*) FROM lists").fetchone()[0] == 3
    assert br.get("/api/bridge/inbox").json()["has_tasks_list"] is False
    tasks = ana.post("/api/me/tasks").json()["id"]  # made by the app meanwhile: the same change
    do(br, "task_update", iid, {"list_id": "tasks"}, rev=rev)
    assert row(conn, iid)["list_id"] == tasks


def test_conflict_when_the_destination_changed(br, ana, gtd, conn):
    kept = make_list(ana, name="Garden")
    f = {"list_id": kept}
    rev = check(br, "task_update", gtd.milk, f)["target_rev"]
    ana.sync([{"entity": "list", "id": kept, "ts": db.now_ms(), "fields": {"color": 3, "position": 7}}])
    assert check(br, "task_update", gtd.milk, f)["target_rev"] == rev
    share(ana, kept)
    why = do(br, "task_update", gtd.milk, f, rev=rev, status=409)
    assert "place it goes to, changed" in why and "shared with 'ben'" in why
    rev = check(br, "task_update", gtd.milk, f)["target_rev"]
    ana.delete(f"/api/lists/{kept}")
    assert do(br, "task_update", gtd.milk, f, rev=rev, status=409) == "there is no such list; nothing was done"
    f = {"project_id": gtd.house, "first": True}
    rev = check(br, "task_update", gtd.milk, f)["target_rev"]
    ana.sync([{"entity": "item", "id": gtd.sign, "ts": db.now_ms(), "fields": {"position": 1.5}}])
    assert check(br, "task_update", gtd.milk, f)["target_rev"] == rev  # the order of the steps does not matter
    ana.patch(f"/api/items/{gtd.house}", {"done": True})
    assert "is done; nothing was done" in do(br, "task_update", gtd.milk, f, rev=rev, status=409)
    assert row(conn, gtd.milk)["list_id"] == gtd.inbox


def test_new_project(br, ana, conn):
    f = {"name": "Trip", "goal": "Seen Rome", "area": "personal", "steps": ["Pick dates", "Book", "Pack"], "focus": True}
    before = list(conn.iterdump())
    c = check(br, "project_create", None, f)
    assert c["summary"] == ("Create the project 'Trip' in Tasks: goal 'Seen Rome'; area 'Personal'; next action 'Pick dates'; "
                            "then 'Book', 'Pack'; put it in Focus")
    assert check(br, "project_create", None, f) == c
    drop = lambda rows: [x for x in rows if "bridge_keys" not in x]  # noqa: E731
    assert drop(conn.iterdump()) == drop(before)
    cid = uid()
    first = do(br, "project_create", None, f, id=cid, rev=c["target_rev"])
    assert do(br, "project_create", None, f, id=cid, rev=c["target_rev"]) == first
    p = row(conn, first["target_id"])
    assert (p["list_id"], p["kind"], p["name"], p["text"], p["goal"], p["area"], p["parent_id"]) == (
        db.tasks_of(conn, 1), "project", "Trip", "Trip", "Seen Rome", "personal", None)
    assert order(conn, p["id"]) == ["Pick dates", "Book", "Pack"]
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 4
    assert [i["id"] for i in ana.get("/api/focus").json()] == [p["id"]]
    assert br.get("/api/bridge/projects").json()["projects"][0]["steps"][0]["next_action"]


def test_task_becomes_a_project(br, ana, gtd, conn):
    ana.patch(f"/api/items/{gtd.milk}", {"notes": "n", "state": "waiting", "waiting_for": "Ben", "due": "2030-01-01"})
    r = do(br, "project_create", gtd.milk, {"name": "Milk", "steps": ["a", "b"]})
    assert r["target_id"] == gtd.milk and r["summary"] == (
        "Turn the task 'Buy milk' from Inbox into the project 'Milk' in Tasks: state from waiting to to do; "
        "waiting for from 'Ben' to (nobody); next action 'a'; then 'b'")
    i = row(conn, gtd.milk)
    assert (i["kind"], i["name"], i["text"], i["notes"], i["due"], i["state"], i["list_id"]) == (
        "project", "Milk", "Buy milk", "n", "2030-01-01", "normal", gtd.tasks)
    assert order(conn, gtd.milk) == ["a", "b"]
    assert "already a project" in check(br, "project_create", gtd.milk, {"name": "x", "steps": ["a"]}, 422)
    # With steps of its own: they go along, new ones go before them.
    kept = make_list(ana, name="Garden")
    top = make_item(ana, kept, "top")
    sub = make_item(ana, kept, "sub", parent_id=top)
    assert check(br, "project_create", top, {"name": "Top"})["summary"] == (
        "Turn the task 'top' from the list 'Garden' into the project 'Top' in Tasks, with its 1 step")
    assert do(br, "project_create", top, {"name": "Top", "steps": ["x", "y"]})["summary"].endswith(
        "with its 1 step: next action 'x'; then 'y'; these come before the steps it has")
    assert order(conn, top) == ["x", "y", "sub"] and row(conn, sub)["list_id"] == gtd.tasks


@pytest.mark.parametrize("fields, why", [
    ({}, "required"), ({"steps": ["a"]}, "name is required"), ({"name": " ", "steps": ["a"]}, "empty"), ({"name": "x" * 201, "steps": ["a"]}, "limit"),
    ({"name": "x"}, "at least one step"), ({"name": "x", "steps": []}, "at least one step"), ({"name": "x", "steps": "a"}, "list of texts"),
    ({"name": "x", "steps": [" "]}, "empty"), ({"name": "x", "steps": [1]}, "must be text"), ({"name": "x", "steps": ["a"] * 11}, "at most 10"),
    ({"name": "x", "steps": ["a"], "area": "nope"}, "no such area"), ({"name": "x", "steps": ["a"], "focus": None}, "true or false"),
    ({"name": "x", "steps": ["a"], "goal": 1}, "must be text"), ({"name": "x", "steps": ["a"], "due": "2030-01-01"}, "unknown field"),
])
def test_project_create_refuses(br, fields, why):
    assert why in check(br, "project_create", None, fields, 422)


def test_not_every_item_can_become_a_project(br, ana, ben, gtd):
    f = {"name": "x", "steps": ["a"]}
    shop = make_list(ana, "shopping", "Shop")
    note = make_item(ana, gtd.tasks, "note", kind="reference")
    for iid, why in ((gtd.bank, "out of its project"), (gtd.paid, "already done"), (make_item(ana, shop, "m"), "not a task"), (note, "not a task")):
        assert why in check(br, "project_create", iid, f, 422)
    assert "no such" in check(br, "project_create", make_item(ben, make_list(ben), "z"), f, 404)


def test_list_create(br, ana, conn):
    f = {"name": " Garden ", "kind": "shopping"}
    c, cid = check(br, "list_create", None, f), uid()
    assert c["summary"] == "Create the private shopping list 'Garden'"
    r = do(br, "list_create", None, f, id=cid, rev=c["target_rev"])
    assert do(br, "list_create", None, f, id=cid, rev=c["target_rev"]) == r
    li, = [x for x in br.get("/api/bridge/lists").json()["lists"] if x["name"] == "Garden"]
    assert (li["id"], li["kind"], li["shared_with"]) == (r["target_id"], "shopping", [])
    assert next(x for x in ana.sync()["lists"] if x["id"] == li["id"])["pinned"]
    for bad in ({"name": "x"}, {"kind": "tasks"}, {"name": "", "kind": "tasks"}, {"name": "x", "kind": "notes"}, {"name": "x", "kind": []},
                {"name": "x", "kind": "tasks", "color": 1}):
        check(br, "list_create", None, bad, 422)
    assert "no target_id" in check(br, "list_create", "x", f, 422)


def test_an_owner_sees_new_lists(br, ana, ben, conn):
    """Lists of a user with an owner are shared with the owner, also the Tasks list that is not there yet."""
    db.set_owner(conn, 1, 2)
    iid = make_item(ana, make_list(ana, name="L"), "x")
    ben.sync()
    c = check(br, "task_update", iid, {"list_id": "tasks"})
    assert c["summary"].endswith("to Tasks. The list 'L' is shared with 'ben'. The list 'ana tasks' is shared with 'ben'")
    assert "ana tasks' is shared with 'ben', who will now see it" in check(br, "project_create", None, {"name": "P", "steps": ["a"]})["summary"]
    assert check(br, "list_create", None, {"name": "G", "kind": "tasks"})["summary"] == "Create the task list 'G'. It is shared with 'ben'"
    do(br, "task_update", iid, {"list_id": "tasks"}, rev=c["target_rev"])
    assert row(conn, iid)["list_id"] == db.tasks_of(conn, 1)


def test_inbox(br, ana, gtd, conn):
    make_list(ana, "shopping", "Shop")
    b = make_item(ana, gtd.inbox, "has one", notes="n" * 2000)
    make_item(ana, gtd.inbox, "ticked", done=True)
    make_item(ana, gtd.inbox, "a step", parent_id=b)
    br.put(f"/api/bridge/items/{b}/suggestion", {"kind": "task", "why": "short"})
    r = br.get("/api/bridge/inbox").json()
    by = {i["id"]: i for i in r["items"]}
    assert set(by) == {gtd.milk, b} and r["total"] == 2 and r["has_tasks_list"]
    assert by[gtd.milk]["suggestion"] is None and by[b]["suggestion"]["why"] == "short" and len(by[b]["notes"]) == 1000
    assert by[b]["created_at"] == "1970-01-01T01:00:01+01:00"
    old = br.get("/api/bridge/suggest/input").json()
    assert [i["id"] for i in old["items"]] == [gtd.milk] and set(old["items"][0]) == {"id", "text", "notes", "due"}
    assert {k: r[k] for k in ("projects", "areas", "lists")} == {k: old[k] for k in ("projects", "areas", "lists")}


# --- carrying out: once, and only what was said ---------------------------------------------


def test_same_id_is_carried_out_once(br, ana, conn, env, key):
    iid = make_item(ana, make_list(ana), "Water", due=str(today()), repeat="d:1")
    rev, cid = check(br, "task_done", iid)["target_rev"], uid()
    first = do(br, "task_done", iid, id=cid, rev=rev)
    due = row(conn, iid)["due"]
    assert do(br, "task_done", iid, id=cid, rev=rev) == first
    # Also after a restart.
    again = Client(TestClient(create_app(env[2] / "t.db", env[2] / "web")), key, ana.user)
    assert do(again, "task_done", iid, id=cid, rev=rev) == first and row(conn, iid)["due"] == due
    assert "another change" in do(br, "task_delete", iid, id=cid, rev=rev, status=409)
    assert row(conn, iid)["deleted"] == 0


def test_two_calls_at_once(br, ana, conn):
    make_cal(ana)
    f = {"title": "Once", "start": "2030-01-01", "end": "2030-01-01"}
    rev, cid = check(br, "event_create", None, f)["target_rev"], uid()
    gatebar = threading.Barrier(6)

    def go(_):
        gatebar.wait()
        return do(br, "event_create", None, f, id=cid, rev=rev)

    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(go, range(6)))
    assert all(r == res[0] for r in res)
    assert [r["id"] for r in conn.execute("SELECT id FROM events")] == [res[0]["target_id"]]


def test_conflict_when_the_target_changed(br, ana, conn):
    lid = make_list(ana)
    iid = make_item(ana, lid, "X")
    rev = check(br, "task_update", iid, {"due": "2030-01-01"})["target_rev"]
    ana.patch(f"/api/items/{iid}", {"notes": "new"})
    why = do(br, "task_update", iid, {"due": "2030-01-01"}, rev=rev, status=409)
    assert "changed since you were asked; nothing was done" in why and row(conn, iid)["due"] is None
    rev = check(br, "task_update", iid, {"due": "2030-01-01"})["target_rev"]
    do(br, "task_update", iid, {"due": "2030-01-02"}, rev=rev, status=409)  # not the change that was checked
    ana.sync([{"entity": "item", "id": iid, "ts": db.now_ms(), "fields": {"position": 5.0}}])
    do(br, "task_update", iid, {"due": "2030-01-01"}, rev=rev)  # reordering the list is no change of the task
    rev = check(br, "task_done", iid)["target_rev"]
    ana.delete(f"/api/items/{iid}")
    assert "no such task any more" in do(br, "task_done", iid, rev=rev, status=409)


def test_nothing_is_written_when_a_part_is_refused(br, ana, conn, monkeypatch):
    cal = make_cal(ana)
    sid = make_event(ana, cal, "Choir", repeat="w:1")
    target = f"series:{sid}@{ahead()}"
    oid = f"{sid}@{ahead(3)}"
    do(br, "event_update", oid, {"title": "Special"})
    rev = check(br, "event_delete", target)["target_rev"]
    real, n = cal_sync.apply_change, []

    def second_fails(*a):
        n.append(1)
        return "boom" if len(n) == 2 else real(*a)

    monkeypatch.setattr(cal_sync, "apply_change", second_fails)
    assert "boom" in do(br, "event_delete", target, rev=rev, status=409)
    assert conn.execute("SELECT COUNT(*) FROM events WHERE deleted = 0").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM bridge_changes").fetchone()[0] == 1


# --- changes to events -------------------------------------------------------------------


def test_event_move_and_edit(br, ana, conn):
    d = ahead()
    cal = make_cal(ana)
    eid = make_event(ana, cal, d=d)
    c = check(br, "event_update", eid, {"start": at(d + timedelta(days=1), "9:00")})
    assert c["summary"] == f"Move 'Dentist' from {say(d)} 10:00-11:00 to {say(d + timedelta(days=1))} 9:00-10:00"
    do(br, "event_update", eid, {"start": at(d + timedelta(days=1), "9:00")})
    e = row(conn, eid, "events")
    assert (e["dt_start"], e["dt_end"]) == (stored(d + timedelta(days=1), "9:00"), stored(d + timedelta(days=1), "10:00"))
    d += timedelta(days=1)
    s = check(br, "event_update", eid, {"end": at(d, "9:30"), "location": "Main St 1", "title": "Doctor", "notes": "x"})["summary"]
    assert s == (f"Change 'Dentist': time from {say(d)} 9:00-10:00 to {say(d)} 9:00-9:30; title from 'Dentist' to 'Doctor'; "
                 "location from (empty) to 'Main St 1'; notes from (empty) to 'x'")
    s = check(br, "event_update", eid, {"all_day": True, "start": str(d), "end": str(d + timedelta(days=1))})["summary"]
    assert s == f"Move 'Dentist' from {say(d)} 9:00-10:00 to {say(d)} - {say(d + timedelta(days=1))} (all day)"
    do(br, "event_update", eid, {"all_day": True, "start": str(d), "end": str(d + timedelta(days=1))})
    e = row(conn, eid, "events")
    assert (e["all_day"], e["dt_start"], e["dt_end"]) == (1, str(d), str(d + timedelta(days=2)))


def test_event_create_and_delete(br, ana, conn):
    d = ahead()
    assert "no calendar" in check(br, "event_create", None, {"title": "x", "start": str(d), "end": str(d)}, 422)
    make_cal(ana)
    f = {"title": "Dentist", "start": at(d, "10:00"), "end": at(d, "11:00"), "location": "Main St", "notes": "card"}
    assert check(br, "event_create", None, f)["summary"] == (
        f"Add the event 'Dentist' on {say(d)} 10:00-11:00 to the calendar 'Personal'; location 'Main St'; notes 'card'")
    eid = do(br, "event_create", None, f)["target_id"]
    e, = events(br, d, d)
    assert (e["id"], e["start"], e["end"], e["location"]) == (eid, f["start"], f["end"], "Main St")
    assert row(conn, eid, "events")["tz"] == "Europe/Ljubljana"
    assert check(br, "event_delete", eid)["summary"] == f"Delete the event 'Dentist' on {say(d)} 10:00-11:00"
    do(br, "event_delete", eid)
    assert events(br, d, d) == []
    assert "no such event" in check(br, "event_delete", eid, status=404)


@pytest.mark.parametrize("fields, why", [
    ({"title": "x", "start": "2030-01-01T10:00:00+01:00"}, "end is required"), ({"start": "2030-01-01", "end": "2030-01-01"}, "title is required"),
    ({"title": " ", "start": "2030-01-01", "end": "2030-01-01"}, "empty"), ({"title": "x", "start": "2030-01-02", "end": "2030-01-01"}, "ends before"),
    ({"title": "x", "start": "2030-01-01T10:00:00Z", "end": "2030-01-01T10:00:00Z"}, "after start"),
    ({"title": "x", "start": "2030-01-01T10:00", "end": "2030-01-01T11:00"}, "offset"),
    ({"title": "x", "start": "2030-01-01", "end": "2030-01-01T11:00:00Z"}, "dates"),
    ({"title": "x", "start": "2030-01-01", "end": "2030-01-01", "all_day": False}, "all_day"),
    ({"title": "x", "start": "2030-01-01", "end": "2032-01-01"}, "at most"), ({"title": "x", "start": 5, "end": "2030-01-01T10:00:00Z"}, "offset"),
    ({"title": "x", "start": "2030-01-01", "end": "2030-01-01", "all_day": "yes"}, "true or false"),
    ({"title": "x", "start": "2030-01-01", "end": "2030-01-01", "attendees": []}, "unknown field"),
    ({"title": "x", "start": None, "end": None}, "cleared"), ({"title": "x", "start": "0001-01-01T00:00:00+02:00", "end": "x"}, "offset"),
    ({"title": "x", "start": "2030-01-01", "end": "2030-01-01", "repeat": "d:1"}, "unknown field"),
])
def test_event_create_refuses(br, ana, fields, why):
    make_cal(ana)
    assert why in check(br, "event_create", None, fields, 422)


def test_one_event_of_a_local_series(br, ana, conn):
    cal, d = make_cal(ana), ahead()
    sid = make_event(ana, cal, "Choir", d, repeat="w:1")
    w2, w3 = d + timedelta(days=7), d + timedelta(days=14)
    c = check(br, "event_update", f"{sid}@{w2}", {"start": at(w2, "12:00")})
    assert c["summary"] == f"Move 'Choir' from {say(w2)} 10:00-11:00 to {say(w2)} 12:00-13:00. Only this one event of the repeating series"
    new = do(br, "event_update", f"{sid}@{w2}", {"start": at(w2, "12:00")})["target_id"]
    got = events(br, d, w3)
    assert [(e["id"], e["start"]) for e in got] == [
        (f"{sid}@{d}", at(d, "10:00")), (new, at(w2, "12:00")), (f"{sid}@{w3}", at(w3, "10:00"))]
    assert got[1]["series_id"] == f"series:{sid}@{w2}"
    check(br, "event_update", f"{sid}@{w2}", {"title": "x"}, 404)  # it has a row of its own now
    check(br, "event_update", f"{sid}@{d + timedelta(days=1)}", {"title": "x"}, 404)
    assert "use the id of one event" in check(br, "event_delete", sid, status=422)
    do(br, "event_delete", new)
    do(br, "event_delete", f"{sid}@{w3}")
    assert [e["id"] for e in events(br, d, w3)] == [f"{sid}@{d}"]
    assert json.loads(row(conn, sid, "events")["exdates"]) == [str(w2), str(w3)]


def test_a_whole_local_series(br, ana, conn):
    """The time of day moves for all events, also across a change of summer time and for one changed on its own."""
    cal = make_cal(ana)
    d = date(2027, 3, 15)  # summer time starts on 28 March 2027
    sid = make_event(ana, cal, "Choir", d, repeat="w:1")
    single = do(br, "event_update", f"{sid}@2027-03-22", {"title": "Concert"})["target_id"]
    t = f"series:{sid}@2027-03-29"
    f = {"start": "2027-03-29T18:30:00+02:00", "end": "2027-03-29T20:00:00+02:00"}
    assert check(br, "event_update", t, f)["summary"] == (
        "Move all events of the repeating series 'Choir' from 10:00-11:00 to 18:30-20:00, past ones too. "
        "1 event changed on its own stay as they are")
    do(br, "event_update", t, f)
    got = [(e["id"], e["start"], e["end"]) for e in events(br, "2027-03-15", "2027-03-29")]
    assert got == [(f"{sid}@2027-03-15", "2027-03-15T18:30:00+01:00", "2027-03-15T20:00:00+01:00"),
                   (single, "2027-03-22T10:00:00+01:00", "2027-03-22T11:00:00+01:00"),
                   (f"{sid}@2027-03-29", "2027-03-29T18:30:00+02:00", "2027-03-29T20:00:00+02:00")]
    assert "not its day" in check(br, "event_update", t, {"start": "2027-03-30T18:30:00+02:00"}, 422)
    assert "between all-day and timed" in check(br, "event_update", t, {"all_day": True, "start": "2027-03-29"}, 422)
    other = make_cal(ana, "Other")
    assert "only the whole series" in check(br, "event_update", single, {"calendar_id": other}, 422)
    do(br, "event_update", t, {"calendar_id": other})
    assert {e["calendar"] for e in events(br, "2027-03-15", "2027-03-29")} == {"Other"}
    assert check(br, "event_delete", t)["summary"] == "Delete all events of the repeating series 'Choir', past ones too"
    do(br, "event_delete", t)
    assert events(br, "2027-03-15", "2027-03-29") == []


def test_all_day_series(br, ana):
    cal = make_cal(ana)
    sid = uid()
    cal_push(ana, {"entity": "event", "id": sid, "ts": 1, "fields": {"calendar_id": cal, "title": "Rent", "all_day": True,
                                                                     "start": "2027-01-31", "end": "2027-02-01", "repeat": "m:1"}})
    assert [e["start"] for e in events(br, "2027-02-01", "2027-03-31")] == ["2027-02-28", "2027-03-31"]
    do(br, "event_update", f"{sid}@2027-02-28", {"start": "2027-02-26"})
    got = events(br, "2027-02-01", "2027-03-31")
    assert [(e["start"], e["end"]) for e in got] == [("2027-02-26", "2027-02-26"), ("2027-03-31", "2027-03-31")]


def test_read_only_calendars(br, ana, conn):
    d = ahead()
    for kind, why in (("ics", "a subscribed calendar"), ("outlook", "Outlook calendars can only be read"), ("google", "does not allow changes")):
        cal = remote_cal(conn, kind, writable=0, name="Holidays")
        eid = remote_event(conn, cal, "e1", d)
        for a in (("event_update", eid, {"title": "x"}), ("event_delete", eid, None),
                  ("event_create", None, {"title": "x", "start": str(d), "end": str(d), "calendar_id": cal})):
            got = check(br, *a, status=422)
            assert got.startswith("the calendar 'Holidays' is read-only (") and why in got
            do(br, *a, rev=1, status=409)
    assert not any(e["can_change"] for e in events(br, d, d))
    assert conn.execute("SELECT COUNT(*) FROM events WHERE push IS NOT NULL").fetchone()[0] == 0


def test_google_event_is_queued_for_the_provider(br, ana, conn):
    cal, d = remote_cal(conn), ahead()
    eid = remote_event(conn, cal, "e1", d, guests=[{"email": "b@x.si", "name": "Bine"}, {"email": "c@x.si", "name": None}])
    f = {"start": at(d, "14:00")}
    assert check(br, "event_update", eid, f)["summary"] == (
        f"Move 'Standup' from {say(d)} 9:00-9:15 to {say(d)} 14:00-14:15. It has 2 guests: 'Bine', 'c@x.si'")
    do(br, "event_update", eid, f)
    assert (row(conn, eid, "events")["push"], row(conn, eid, "events")["dt_end"]) == ("update", stored(d, "14:15"))
    do(br, "event_delete", eid)
    assert row(conn, eid, "events")["push"] == "delete"
    new = do(br, "event_create", None, {"title": "n", "start": at(d, "8:00"), "end": at(d, "9:00"), "calendar_id": cal})["target_id"]
    assert row(conn, new, "events")["push"] == "create" and row(conn, new, "events")["ext_id"]
    mine = make_event(ana, make_cal(ana))
    assert "different accounts" in check(br, "event_update", mine, {"calendar_id": cal}, 422)


def test_google_series_one_or_all(br, ana, conn):
    cal, d = remote_cal(conn), ahead()
    a, b = (remote_event(conn, cal, f"s_{n}", d + timedelta(days=7 * n), series="s") for n in range(2))
    e = events(br, d, d)[0]
    assert (e["id"], e["series_id"]) == (a, f"series:{a}")
    do(br, "event_update", a, {"title": "One"})
    assert [row(conn, i, "events")["push"] for i in (a, b)] == ["update", None]
    s = check(br, "event_update", f"series:{b}", {"start": at(d + timedelta(days=7), "9:30")})["summary"]
    assert s == "Move all events of the repeating series 'Standup' from 9:00-9:15 to 9:30-9:45, past ones too"
    do(br, "event_update", f"series:{b}", {"start": at(d + timedelta(days=7), "9:30")})
    assert row(conn, b, "events")["push"] == "update_all" and row(conn, a, "events")["dt_start"] == stored(d, "9:30")
    do(br, "event_delete", f"series:{b}")
    assert events(br, d, d + timedelta(days=7)) == []
    assert row(conn, b, "events")["push"] == "delete_all"


def test_shared_calendar_is_named(br, ana, ben):
    cal = make_cal(ana, "Family")
    eid = make_event(ana, cal)
    ana.post(f"/api/cal/calendars/{cal}/members", {"user_id": ben.user["id"]})
    assert check(br, "event_delete", eid)["summary"].endswith(". The calendar 'Family' is shared with 'ben'")


# --- suggestions ---------------------------------------------------------------------------


def test_suggest_wait(br):
    assert bridge.request_suggestions(1) == {"queued": False, "reason": "offline"}
    assert br.get("/api/bridge/suggest/wait?wait=0").json() == {"wanted": False}
    assert bridge.request_suggestions(1) == {"queued": True}
    assert bridge.request_suggestions(1) == {"queued": False, "reason": "running"}
    assert br.get("/api/bridge/suggest/wait?wait=0").json() == {"wanted": True}
    assert br.get("/api/bridge/suggest/wait?wait=0").json() == {"wanted": False}
    with ThreadPoolExecutor(1) as ex:
        held = ex.submit(br.get, "/api/bridge/suggest/wait?wait=20")
        t0 = datetime.now(UTC)
        while not bridge.request_suggestions(1)["queued"]:
            assert datetime.now(UTC) - t0 < timedelta(seconds=5)
        assert held.result(5).json() == {"wanted": True}


def test_a_caller_that_left_does_not_take_the_request(tc, br):
    bridge._suggest_polled[1] = db.now_ms()
    bridge.request_suggestions(1)

    async def run():
        sent = []
        async def receive():
            return {"type": "http.disconnect"}  # what uvicorn says once the caller is gone

        async def send(m):
            sent.append(m)

        await tc.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
                      "path": "/api/bridge/suggest/wait", "raw_path": b"/api/bridge/suggest/wait", "root_path": "",
                      "query_string": b"wait=5", "headers": [(b"authorization", f"Bearer {br.token}".encode())],
                      "client": ("127.0.0.1", 1), "server": ("x", 80)}, receive, send)

    asyncio.run(run())
    assert br.get("/api/bridge/suggest/wait?wait=0").json() == {"wanted": True}


def test_suggest_input(tc, br, ana, conn):
    inbox, tasks = db.inbox_of(conn, 1), ana.post("/api/me/tasks").json()["id"]
    a = make_item(ana, inbox, "captured", notes="n" * 2000)
    b = make_item(ana, inbox, "has one")
    br.put(f"/api/bridge/items/{b}/suggestion", {"kind": "task"})
    p = make_item(ana, tasks, "house", kind="project", name="House")
    make_item(ana, tasks, "bank", parent_id=p)
    make_list(ana, "shopping", "Shop")
    got = br.get("/api/bridge/suggest/input").json()
    assert [i["id"] for i in got["items"]] == [a] and got["projects"][0]["steps"] == ["bank"] and [x["name"] for x in got["lists"]] == ["Shop"]


def test_put_suggestion(br, ana, ben, conn):
    iid = make_item(ana, db.inbox_of(conn, 1), "x")
    url = f"/api/bridge/items/{iid}/suggestion"
    r = br.put(url, {"kind": "task", "state": "normal", "why": "short"})
    assert r.status_code == 200 and r.json()["suggestion"]["by"] == "agent"
    assert br.put(url, {"kind": "nope"}).status_code == 422
    assert br.put(url, None).json()["suggestion"] is None
    other = make_item(ana, make_list(ana), "y")
    assert br.put(f"/api/bridge/items/{other}/suggestion", {"kind": "task"}).status_code == 409
    theirs = make_item(ben, make_list(ben), "z")
    assert br.put(f"/api/bridge/items/{theirs}/suggestion", {"kind": "task"}).status_code == 403
    assert br.put(f"/api/bridge/items/{uid()}/suggestion", {"kind": "task"}).status_code == 404
