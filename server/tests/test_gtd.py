"""Task states (shared) and Focus (personal)."""

import asyncio

from conftest import make_item, make_list
from test_live import Stream, run_in_thread
from todo_server import db, push, sync


def focus(c, iid, on, ts=2000):
    return c.sync([{"entity": "focus", "id": iid, "ts": ts, "fields": {"on": on}}], since=0)


def shared_item(ana, ben, **extra):
    lid = make_list(ana)
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    return lid, make_item(ana, lid, "task", **extra)


def item_of(c, iid):
    return next(i for i in c.sync()["items"] if i["id"] == iid)


def test_state_fields_default_and_sync(ana, ben):
    lid, iid = shared_item(ana, ben)
    it = item_of(ben, iid)
    assert (it["state"], it["waiting_for"], it["state_date"]) == ("normal", None, None)
    ana.sync([{"entity": "item", "id": iid, "ts": 2000,
               "fields": {"state": "waiting", "waiting_for": "  Ana ", "state_date": "2026-12-01"}}])
    it = item_of(ben, iid)
    assert (it["state"], it["waiting_for"], it["state_date"]) == ("waiting", "Ana", "2026-12-01")


def test_state_fields_merge_per_field(ana, ben):
    lid, iid = shared_item(ana, ben)
    ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"state": "later"}}])
    ben.sync([{"entity": "item", "id": iid, "ts": 2000, "fields": {"state": "waiting", "waiting_for": "Cy"}}])
    it = item_of(ana, iid)
    assert it["state"] == "later"  # older write loses on its field
    assert it["waiting_for"] == "Cy"  # but its other field is kept


def test_state_validation(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    for fields in ({"state": "soon"}, {"state_date": "tomorrow"}, {"waiting_for": 5}):
        r = ana.sync([{"entity": "item", "id": iid, "ts": 2000, "fields": fields}])
        assert r["rejected"], fields
    iid2 = make_item(ana, lid, "x", state="later", state_date="2026-12-01")
    assert item_of(ana, iid2)["state"] == "later"


def test_focus_is_per_user(ana, ben):
    lid, iid = shared_item(ana, ben)
    r = focus(ana, iid, True)
    assert r["focus"] == [{"id": iid, "on": True, "rev": r["focus"][0]["rev"]}]
    assert focus(ben, iid, False)["focus"] == []  # ben sees nothing of ana's Focus
    assert ben.sync()["focus"] == []
    assert [i["id"] for i in ana.get("/api/focus").json()] == [iid]
    assert ben.get("/api/focus").json() == []
    ben_items = ben.get(f"/api/lists/{lid}/items").json()
    assert ben_items[0]["focus"] is False
    assert ana.get(f"/api/lists/{lid}/items").json()[0]["focus"] is True


def test_focus_needs_membership(ana, ben):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    assert focus(ben, iid, True)["focus"] == []


def test_focus_lww_and_incremental_pull(ana, ben):
    lid, iid = shared_item(ana, ben)
    cur = focus(ana, iid, True, 2000)["cursor"]
    assert focus(ana, iid, False, 1500)["focus"][0]["on"] is True  # older write ignored
    r = ana.sync([{"entity": "focus", "id": iid, "ts": 3000, "fields": {"on": False}}], since=cur)
    assert r["focus"][0]["on"] is False


def test_focus_cleared_by_done_delete_and_state(ana, ben):
    lid = make_list(ana)
    for fields in ({"done": True, "done_at": 5000}, {"deleted": True}, {"state": "waiting"}, {"state": "later"}):
        iid = make_item(ana, lid)
        focus(ana, iid, True)
        r = ana.sync([{"entity": "item", "id": iid, "ts": 4000, "fields": fields}], since=0)
        assert {"id": iid, "on": False} == {k: v for k, v in next(f for f in r["focus"] if f["id"] == iid).items() if k != "rev"}
        assert iid not in [i["id"] for i in ana.get("/api/focus").json()]


def test_focus_refused_for_waiting_item(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, state="waiting")
    r = focus(ana, iid, True)
    assert [f["on"] for f in r["focus"]] == [False]
    assert ana.get("/api/focus").json() == []


def test_focus_view_skips_stale_rows(ana, conn):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    focus(ana, iid, True)
    # A stale active row for a done item (as if cleaning had not run).
    conn.execute("UPDATE items SET done = 1 WHERE id = ?", (iid,))
    assert ana.get("/api/focus").json() == []


def test_rest_focus_state_and_filter(ana):
    lid = make_list(ana)
    a, b = make_item(ana, lid, "a"), make_item(ana, lid, "b")
    r = ana.patch(f"/api/items/{a}", {"focus": True})
    assert r.json()["focus"] is True
    r = ana.patch(f"/api/items/{b}", {"state": "waiting", "waiting_for": "Cy", "state_date": "2026-12-02", "focus": True})
    assert r.json()["state"] == "waiting" and r.json()["focus"] is False
    assert [i["id"] for i in ana.get(f"/api/lists/{lid}/items?state=waiting").json()] == [b]
    r = ana.patch(f"/api/items/{a}", {"state": "later"})  # leaves Focus
    assert "focus" not in r.json() and ana.get("/api/focus").json() == []
    assert ana.patch(f"/api/items/{a}", {"state": "bogus"}).status_code == 422
    r = ana.post("/api/items", {"id": "00000000-0000-4000-8000-000000000001", "list_id": lid, "text": "c", "state": "later"})
    assert r.json()["state"] == "later"


def test_focus_limit_setting(ana):
    assert ana.get("/api/me").json()["focus_limit"] == 5
    assert ana.patch("/api/me", {"focus_limit": 0}).json()["focus_limit"] == 0
    assert ana.sync()["focus_limit"] == 0
    assert ana.patch("/api/me", {"focus_limit": -1}).status_code == 422
    ana.patch("/api/me", {"email": "a@b.co"})
    assert ana.get("/api/me").json()["focus_limit"] == 0  # email edit leaves the limit alone


def test_later_returns_on_its_date(ana, ben, tmp_path, env):
    lid, iid = shared_item(ana, ben)
    ana.sync([{"entity": "item", "id": iid, "ts": 2000, "fields": {"state": "later", "state_date": "2026-12-10"}}])
    path = tmp_path / "t.db"
    assert push.wake_later_once(path, "2026-12-09") == 0
    assert item_of(ben, iid)["state"] == "later"
    cur = ben.sync()["cursor"]
    assert push.wake_later_once(path, "2026-12-10") == 1
    r = ben.sync(since=cur)  # a normal item write: the other member pulls it
    it = next(i for i in r["items"] if i["id"] == iid)
    assert (it["state"], it["state_date"], it["due"]) == ("normal", None, "2026-12-10")
    assert push.wake_later_once(path, "2026-12-11") == 0
    # a later edit by a client wins over the wake-up if newer; the wake-up itself beats the old write
    ana.sync([{"entity": "item", "id": iid, "ts": 2500, "fields": {"state": "later"}}])
    assert item_of(ana, iid)["state"] == "normal"


def test_later_without_date_stays(ana, tmp_path, env):
    lid = make_list(ana)
    iid = make_item(ana, lid, state="later")
    assert push.wake_later_once(tmp_path / "t.db", "2099-01-01") == 0
    assert item_of(ana, iid)["state"] == "later"


def test_later_wake_keeps_existing_due(ana, tmp_path, env):
    lid = make_list(ana)
    iid = make_item(ana, lid, state="later", state_date="2026-12-10", due="2026-12-20")
    push.wake_later_once(tmp_path / "t.db", "2026-12-10")
    assert item_of(ana, iid)["due"] == "2026-12-20"


def test_focus_live_update_reaches_owner_only(tc, login):
    ana, ben = login("ana"), login("ben")
    lid, iid = shared_item(ana, ben)

    async def go():
        async with Stream(tc.app, ana.token) as sa, Stream(tc.app, ben.token) as sb:
            await sa.event()
            await sb.event()
            await run_in_thread(focus, ana, iid, True)
            assert "event: changed" in await sa.event()
            assert await sb.quiet()
            await run_in_thread(ana.sync, [{"entity": "item", "id": iid, "ts": 9000, "fields": {"state": "waiting"}}])
            assert "event: changed" in await sb.event()  # a state change is shared

    asyncio.run(go())


def test_purge_drops_focus_rows(ana, conn):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    focus(ana, iid, True)
    ana.sync([{"entity": "item", "id": iid, "ts": 5000, "fields": {"deleted": True}}])
    db.purge_deleted(conn, now=5000 + db.TRASH_MS + 10)
    assert conn.execute("SELECT COUNT(*) FROM item_focus").fetchone()[0] == 0
