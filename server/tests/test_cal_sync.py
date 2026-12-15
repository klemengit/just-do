"""Calendar sync, sharing, per-user view, static fallback."""

import uuid

from conftest import uid

from todo_server import db


def csync(c, changes=(), since=0, pull=True):
    r = c.post("/api/cal/sync", {"since": since, "pull": pull, "changes": list(changes)})
    assert r.status_code == 200, r.text
    return r.json()


def cal(id, ts=1000, **f):
    return {"entity": "calendar", "id": id, "ts": ts, "fields": {"name": "Home", **f}}


def ev(id, cal_id, ts=1000, **f):
    fields = {"calendar_id": cal_id, "title": "Lunch", "start": "2026-05-03T10:00:00Z", "end": "2026-05-03T11:00:00Z",
              "all_day": False, **f}
    return {"entity": "event", "id": id, "ts": ts, "fields": fields}


def make_cal(c, **f):
    cid = uid()
    assert not csync(c, [cal(cid, **f)])["rejected"]
    return cid


def get_ev(c, eid, since=0):
    return next(e for e in csync(c, since=since)["events"] if e["id"] == eid)


def test_create_calendar_and_event(ana):
    cid = make_cal(ana, color="#112233")
    eid = uid()
    assert not csync(ana, [ev(eid, cid, tz="Europe/Ljubljana", location="x", repeat="w:1:mo",
                              repeat_until="2026-12-31", exdates=["2026-05-10"])])["rejected"]
    out = csync(ana)
    c = next(x for x in out["calendars"] if x["id"] == cid)
    assert c["kind"] == "local" and c["writable"] and c["owner"] == ana.user["id"]
    assert c["members"] == [ana.user["id"]] and c["color"] == "#112233"
    assert c["hidden"] is False and c["my_color"] is None
    e = next(x for x in out["events"] if x["id"] == eid)
    assert e["title"] == "Lunch" and e["repeat"] == "w:1:mo" and e["exdates"] == ["2026-05-10"]
    assert e["created_by"] == ana.user["id"] and e["deleted"] is False
    assert cid in out["calendar_ids"]
    assert {u["username"] for u in out["users"]} == {"ana", "ben", "cy"}


def test_kind_is_forced_local(ana):
    cid = uid()
    csync(ana, [cal(cid, kind="google", writable=False)])
    c = next(x for x in csync(ana)["calendars"] if x["id"] == cid)
    assert c["kind"] == "local" and c["writable"] is True


def test_field_lww_and_delete(ana):
    cid = make_cal(ana)
    eid = uid()
    csync(ana, [ev(eid, cid, ts=1000)])
    csync(ana, [{"entity": "event", "id": eid, "ts": 3000, "fields": {"title": "New"}}])
    csync(ana, [{"entity": "event", "id": eid, "ts": 2000, "fields": {"title": "Old", "notes": "n"}}])
    e = get_ev(ana, eid)
    assert e["title"] == "New" and e["notes"] == "n"
    csync(ana, [{"entity": "event", "id": eid, "ts": 4000, "fields": {"deleted": True}}])
    e = get_ev(ana, eid)
    assert e["deleted"] and e["deleted_at"] == 4000
    csync(ana, [{"entity": "calendar", "id": cid, "ts": 5000, "fields": {"name": "Renamed"}}])
    assert next(x for x in csync(ana)["calendars"] if x["id"] == cid)["name"] == "Renamed"


def test_pull_since_and_noop_does_not_bump(ana):
    cid = make_cal(ana)
    eid = uid()
    csync(ana, [ev(eid, cid)])
    cur = csync(ana)["cursor"]
    assert csync(ana, [ev(eid, cid)], since=cur)["events"] == []  # same ts, same values
    csync(ana, [{"entity": "event", "id": eid, "ts": 2000, "fields": {"title": "B"}}], since=cur)
    assert [e["id"] for e in csync(ana, since=cur)["events"]] == [eid]


def test_rejections(ana, ben):
    cid = make_cal(ana)
    eid = uid()
    csync(ana, [ev(eid, cid)])
    rej = csync(ben, [ev(uid(), cid), {"entity": "event", "id": eid, "ts": 9000, "fields": {"title": "x"}},
                      cal(cid, ts=9000, name="hack")])["rejected"]
    assert [r["reason"] for r in rej] == ["not a member"] * 3
    assert get_ev(ana, eid)["title"] == "Lunch"
    bad = csync(ana, [
        ev(uid(), cid, start="nope"),
        ev(uid(), cid, start="2026-05-03", end="2026-05-04"),  # date for a timed event
        {"entity": "event", "id": uid(), "ts": 1, "fields": {"calendar_id": cid, "title": "t"}},
        {"entity": "calendar", "id": uid(), "ts": 1, "fields": {}},
        {"entity": "calendar", "id": uid(), "ts": 1, "fields": {"name": "x", "color": "red"}},
        {"entity": "cal_view", "id": uid(), "ts": 1, "fields": {"hidden": True}},
        {"entity": "event", "id": "x", "ts": "1", "fields": {}},
        ev(uid(), cid, repeat="bogus"),
    ])["rejected"]
    assert len(bad) == 8


def test_non_writable_calendar(ana, conn):
    cid = make_cal(ana)
    conn.execute("UPDATE calendars SET kind = 'ics', writable = 0 WHERE id = ?", (cid,))
    r = csync(ana, [ev(uid(), cid)])["rejected"]
    assert r[0]["reason"] == "calendar is not writable"
    conn.execute(
        "INSERT INTO events (id, calendar_id, title, dt_start, dt_end, rev) VALUES ('s1', ?, 'S', '2026-05-03', '2026-05-04', 1)",
        (cid,),
    )
    r = csync(ana, [{"entity": "event", "id": "s1", "ts": 5, "fields": {"title": "mine"}}])["rejected"]
    assert r[0]["reason"] == "calendar is not writable"
    # a writable calendar cannot take events out of it, or receive them from it
    other = make_cal(ana, name="Other")
    e2 = uid()
    csync(ana, [ev(e2, other)])
    r = csync(ana, [{"entity": "event", "id": e2, "ts": 5, "fields": {"calendar_id": cid}}])["rejected"]
    assert r[0]["reason"] == "calendar is not writable"


def test_move_event_needs_both_calendars(ana, ben):
    a, b = make_cal(ana), make_cal(ben, name="B")
    eid = uid()
    csync(ana, [ev(eid, a)])
    r = csync(ana, [{"entity": "event", "id": eid, "ts": 5, "fields": {"calendar_id": b}}])["rejected"]
    assert r[0]["reason"] == "not a member"
    c = make_cal(ana, name="C")
    assert not csync(ana, [{"entity": "event", "id": eid, "ts": 5000, "fields": {"calendar_id": c}}])["rejected"]
    assert get_ev(ana, eid)["calendar_id"] == c


def test_sharing_bumps_revs_and_removal(ana, ben):
    cid = make_cal(ana)
    eid = uid()
    csync(ana, [ev(eid, cid)])
    cur = csync(ana)["cursor"]
    assert csync(ben)["calendar_ids"] == []
    r = ana.post(f"/api/cal/calendars/{cid}/members", {"user_id": ben.user["id"]})
    assert r.status_code == 200 and r.json()["members"] == [ana.user["id"], ben.user["id"]]
    out = csync(ben)
    assert cid in out["calendar_ids"] and [e["id"] for e in out["events"]] == [eid]
    again = csync(ana, since=cur)  # members changed: calendar and events re-sent
    assert [c["id"] for c in again["calendars"]] == [cid] and [e["id"] for e in again["events"]] == [eid]
    # ben can now edit
    assert not csync(ben, [{"entity": "event", "id": eid, "ts": 9000, "fields": {"title": "Ben"}}])["rejected"]
    assert ana.post(f"/api/cal/calendars/{cid}/members", {"user_id": 999}).status_code == 404
    # leave
    assert ben.delete(f"/api/cal/calendars/{cid}/members/{ben.user['id']}").status_code == 200
    assert csync(ben)["calendar_ids"] == []
    assert csync(ana)["calendars"][0]["members"] == [ana.user["id"]]
    assert ana.delete(f"/api/cal/calendars/{cid}/members/{ana.user['id']}").status_code == 400
    assert ben.post(f"/api/cal/calendars/{cid}/members", {"user_id": 1}).status_code == 403


def test_owner_chain_joins_calendar(conn, tc, login):
    kid = db.add_user(conn, "kid", "pw-kid", owner_id=db.get_user_by_name(conn, "ana")["id"])
    ana, kidc = login("ana"), login("kid")
    cid = make_cal(kidc)
    assert cid in csync(ana)["calendar_ids"]


def test_cal_view_is_per_user(ana, ben):
    cid = make_cal(ana)
    ana.post(f"/api/cal/calendars/{cid}/members", {"user_id": ben.user["id"]})
    cur = csync(ana)["cursor"]
    view = lambda ts, **f: {"entity": "cal_view", "id": cid, "ts": ts, "fields": f}  # noqa: E731
    assert not csync(ben, [view(2000, hidden=True, my_color="#AABBCC")])["rejected"]
    mine = next(c for c in csync(ben)["calendars"] if c["id"] == cid)
    assert mine["hidden"] is True and mine["my_color"] == "#aabbcc"
    theirs = next(c for c in csync(ana)["calendars"] if c["id"] == cid)
    assert theirs["hidden"] is False and theirs["my_color"] is None
    assert [c["id"] for c in csync(ben, since=cur)["calendars"]] == [cid]  # reaches the caller's own pull
    csync(ben, [view(1500, hidden=False)])  # older write loses
    assert next(c for c in csync(ben)["calendars"] if c["id"] == cid)["hidden"] is True
    csync(ben, [view(3000, my_color=None)])
    assert next(c for c in csync(ben)["calendars"] if c["id"] == cid)["my_color"] is None
    assert csync(ana, [view(1, hidden=True)])["rejected"] == []
    assert csync(ana)["calendars"][0]["name"] == "Home"


def test_non_owner_delete_of_source_calendar_leaves(ana, ben, conn):
    cid = make_cal(ana)
    ana.post(f"/api/cal/calendars/{cid}/members", {"user_id": ben.user["id"]})
    conn.execute("UPDATE calendars SET kind = 'ics', writable = 0 WHERE id = ?", (cid,))
    csync(ben, [{"entity": "calendar", "id": cid, "ts": 5000, "fields": {"deleted": True}}])
    assert csync(ben)["calendar_ids"] == []
    c = next(c for c in csync(ana)["calendars"] if c["id"] == cid)
    assert c["deleted"] is False and c["members"] == [ana.user["id"]]
    csync(ana, [{"entity": "calendar", "id": cid, "ts": 6000, "fields": {"deleted": True}}])
    assert next(c for c in csync(ana)["calendars"] if c["id"] == cid)["deleted"] is True


def test_todo_sync_unchanged(ana):
    r = ana.post("/api/sync", {"since": 0, "pull": True, "changes": [
        {"entity": "calendar", "id": uid(), "ts": 1, "fields": {"name": "x"}}]})
    assert r.json()["rejected"][0]["reason"] == "malformed change"


def test_purge_old_deleted(ana, conn):
    from todo_server.cal import db as cdb

    cid = make_cal(ana)
    e_old, e_new = uid(), uid()
    csync(ana, [ev(e_old, cid), ev(e_new, cid)])
    now = db.now_ms()
    csync(ana, [{"entity": "event", "id": e_old, "ts": now - db.TRASH_MS - 5000, "fields": {"deleted": True}},
                {"entity": "event", "id": e_new, "ts": now, "fields": {"deleted": True}}])
    assert cdb.purge_deleted(conn) == (1, 0)
    csync(ana, [{"entity": "calendar", "id": cid, "ts": now - db.TRASH_MS - 1000, "fields": {"deleted": True}}])
    assert cdb.purge_deleted(conn) == (1, 1)
    assert conn.execute("SELECT COUNT(*) FROM calendars").fetchone()[0] == 0


def test_static_calendar_fallback(env):
    tc, _, tmp = env
    web = tmp / "web"
    (web / "calendar").mkdir(parents=True)
    (web / "todo").mkdir()
    (web / "todo" / "index.html").write_text("TODO")
    (web / "calendar" / "index.html").write_text("CAL")
    (web / "calendar" / "sw.js").write_text("SW")
    assert tc.get("/calendar/").text == "CAL"
    assert tc.get("/calendar/week/2026-05-03").text == "CAL"
    assert tc.get("/calendar/sw.js").text == "SW"
    assert tc.get("/calendar", follow_redirects=False).headers["location"] == "/calendar/"
    assert tc.get("/todo/").text == "TODO"
    assert tc.get("/todo/x/y").text == "TODO"
    assert tc.get("/nope").status_code == 404
    assert tc.get("/api/cal/nope").status_code in (401, 404)


def test_local_occurrence_override_exdate_and_split(ana):
    """Repeating local events: the client keeps the exceptions; the server stores and returns them."""
    cid = make_cal(ana)
    sid, oid, nid = uid(), uid(), uid()
    assert not csync(ana, [ev(sid, cid, title="Yoga", repeat="d:2")])["rejected"]
    # edit one: its own row names the series and the original start
    over = ev(oid, cid, ts=2000, title="Yoga late", start="2026-05-05T15:00:00Z", end="2026-05-05T16:00:00Z",
              series_id=sid, occurrence_start="2026-05-05T10:00:00Z")
    assert not csync(ana, [over])["rejected"]
    e = get_ev(ana, oid)
    assert e["series_id"] == sid and e["occurrence_start"] == "2026-05-05T10:00:00Z" and e["repeat"] is None
    # delete one: a date in the series' exdates
    assert not csync(ana, [{"entity": "event", "id": sid, "ts": 3000, "fields": {"exdates": ["2026-05-07"]}}])["rejected"]
    assert get_ev(ana, sid)["exdates"] == ["2026-05-07"]
    # this and following: the series ends the day before, a new series starts at the occurrence
    split = [{"entity": "event", "id": sid, "ts": 4000, "fields": {"repeat_until": "2026-05-08"}},
             ev(nid, cid, ts=4000, title="Yoga new", start="2026-05-09T10:00:00Z", end="2026-05-09T11:00:00Z",
                repeat="d:2")]
    assert not csync(ana, split)["rejected"]
    assert get_ev(ana, sid)["repeat_until"] == "2026-05-08" and get_ev(ana, nid)["repeat"] == "d:2"
    # validation, and scope is only meaningful for remote series
    bad = ev(uid(), cid, series_id=sid, occurrence_start="soon")
    assert csync(ana, [bad])["rejected"]
    assert not csync(ana, [{"entity": "event", "id": sid, "ts": 5000, "fields": {"title": "Y", "scope": "all"}}])["rejected"]
    assert get_ev(ana, sid)["title"] == "Y"
