"""Subtasks: one level, same list, cascades on move and delete, merge, live updates."""

import asyncio

from conftest import make_item, make_list
from test_live import Stream, run_in_thread


def item_of(c, iid):
    return next(i for i in c.sync()["items"] if i["id"] == iid)


def change(c, iid, ts, **fields):
    return c.sync([{"entity": "item", "id": iid, "ts": ts, "fields": fields}])


def project(c, lid, n=2):
    pid = make_item(c, lid, "project")
    kids = [make_item(c, lid, f"sub{k}", ts=1100 + k, parent_id=pid, position=float(k)) for k in range(n)]
    return pid, kids


def test_parent_id_defaults_to_null_and_syncs(ana, ben):
    lid = make_list(ana)
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    pid, (k0, _) = project(ana, lid)
    assert item_of(ben, pid)["parent_id"] is None
    assert item_of(ben, k0)["parent_id"] == pid


def test_parent_must_be_in_same_list(ana):
    a, b = make_list(ana), make_list(ana, name="other")
    pid = make_item(ana, a, "p")
    kid = make_item(ana, b, "k", parent_id=pid)  # created at the top level
    assert item_of(ana, kid)["parent_id"] is None
    kid2 = make_item(ana, a, "k2")
    change(ana, kid2, 2000, parent_id=pid)
    assert item_of(ana, kid2)["parent_id"] == pid
    r = change(ana, kid2, 3000, list_id=b, parent_id=pid)  # moved to b, but pid is in a
    got = next(i for i in r["items"] if i["id"] == kid2)
    assert got["parent_id"] is None and got["list_id"] == b
    assert r["rejected"] == []


def test_one_level_only(ana):
    lid = make_list(ana)
    pid, (k0, _) = project(ana, lid)
    grand = make_item(ana, lid, "g", parent_id=k0)  # a subtask cannot be a parent
    assert item_of(ana, grand)["parent_id"] is None
    change(ana, pid, 2000, parent_id=k0)  # a project cannot become a subtask
    assert item_of(ana, pid)["parent_id"] is None
    other = make_item(ana, lid, "o")
    change(ana, other, 2000, parent_id=other)  # nor its own parent
    assert item_of(ana, other)["parent_id"] is None
    change(ana, other, 2100, parent_id="nope")
    assert item_of(ana, other)["parent_id"] is None


def test_rejected_parent_still_tells_the_client(ana):
    lid = make_list(ana)
    pid, (k0, _) = project(ana, lid)
    other = make_item(ana, lid, "o")
    cur = ana.sync()["cursor"]
    r = ana.sync([{"entity": "item", "id": other, "ts": 2000, "fields": {"parent_id": k0}}], since=cur)
    assert [i["id"] for i in r["items"]] == [other]  # re-pulled with the true value
    assert r["items"][0]["parent_id"] is None


def test_clear_parent_makes_it_top_level(ana):
    lid = make_list(ana)
    pid, (k0, _) = project(ana, lid)
    change(ana, k0, 2000, parent_id=None)
    assert item_of(ana, k0)["parent_id"] is None


def test_subtask_moved_alone_becomes_top_level(ana):
    a, b = make_list(ana), make_list(ana, name="other")
    pid, (k0, k1) = project(ana, a)
    change(ana, k0, 2000, list_id=b)
    got = item_of(ana, k0)
    assert (got["list_id"], got["parent_id"]) == (b, None)
    assert item_of(ana, k1)["parent_id"] == pid


def test_moving_parent_moves_subtasks(ana, ben):
    a, b = make_list(ana), make_list(ana, name="other")
    ana.post(f"/api/lists/{a}/members", {"username": "ben"})
    pid, (k0, k1) = project(ana, a)
    cur = ben.sync()["cursor"]
    change(ana, pid, 2000, list_id=b)
    for iid in (pid, k0, k1):
        assert item_of(ana, iid)["list_id"] == b
    assert item_of(ana, k0)["parent_id"] == pid
    r = ben.sync(since=cur)  # ben is not in b: all three left his list
    assert sorted(r["removed_items"]) == sorted([pid, k0, k1])


def test_moving_parent_moves_subtasks_even_with_newer_list_stamp(ana):
    a, b = make_list(ana), make_list(ana, name="other")
    pid, (k0, _) = project(ana, a)
    change(ana, k0, 9000, list_id=a)  # newer stamp on the subtask's list_id
    change(ana, pid, 2000, list_id=b)
    assert item_of(ana, k0)["list_id"] == b


def test_child_change_after_parent_move_keeps_parent(ana):
    a, b = make_list(ana), make_list(ana, name="other")
    pid, (k0, _) = project(ana, a)
    ana.sync([{"entity": "item", "id": pid, "ts": 2000, "fields": {"list_id": b}},
              {"entity": "item", "id": k0, "ts": 2000, "fields": {"list_id": b}}])  # what the web client pushes
    assert item_of(ana, k0)["parent_id"] == pid


def test_delete_parent_deletes_subtasks_and_undo_restores(ana):
    lid = make_list(ana)
    pid, (k0, k1, k2) = project(ana, lid, 3)
    kids = [k0, k1, k2]
    change(ana, k2, 1500, deleted=True)  # deleted earlier on its own
    change(ana, pid, 2000, deleted=True)
    for iid in (pid, k0, k1):
        assert item_of(ana, iid)["deleted"] is True
    change(ana, pid, 3000, deleted=False)
    assert item_of(ana, pid)["deleted"] is False
    assert item_of(ana, k0)["deleted"] is False and item_of(ana, k1)["deleted"] is False
    assert item_of(ana, kids[2])["deleted"] is True  # it was not part of this delete
    assert item_of(ana, k0)["deleted_at"] is None


def test_delete_cascade_via_rest(ana):
    lid = make_list(ana)
    pid, (k0, _) = project(ana, lid)
    assert ana.delete(f"/api/items/{pid}").status_code == 200
    assert item_of(ana, k0)["deleted"] is True


def test_rest_parent_and_counts(ana):
    lid = make_list(ana)
    pid = make_item(ana, lid, "p")
    r = ana.post("/api/items", {"id": "00000000-0000-4000-8000-000000000001", "list_id": lid, "text": "s1", "parent_id": pid})
    assert r.status_code == 200 and r.json()["parent_id"] == pid
    other = make_list(ana, name="other")
    bad = ana.post("/api/items", {"id": "00000000-0000-4000-8000-000000000002", "list_id": other, "text": "s2", "parent_id": pid})
    assert bad.status_code == 422
    sid = r.json()["id"]
    ana.patch(f"/api/items/{sid}", {"done": True})
    ana.post("/api/items", {"id": "00000000-0000-4000-8000-000000000003", "list_id": lid, "text": "s3", "parent_id": pid})
    rows = {i["text"]: i for i in ana.get(f"/api/lists/{lid}/items").json()}
    assert (rows["p"]["subtasks_open"], rows["p"]["subtasks_total"]) == (1, 2)
    assert "subtasks_total" not in rows["s1"]
    assert ana.patch(f"/api/items/{pid}", {"parent_id": sid}).status_code == 422
    assert ana.patch(f"/api/items/{sid}", {"parent_id": None}).json()["parent_id"] is None


def test_parent_id_merges_per_field(ana):
    lid = make_list(ana)
    p1, (k0, _) = project(ana, lid)
    p2 = make_item(ana, lid, "p2")
    change(ana, k0, 3000, parent_id=p2)
    change(ana, k0, 2000, parent_id=p1, text="renamed")  # older: loses parent_id, keeps text
    got = item_of(ana, k0)
    assert (got["parent_id"], got["text"]) == (p2, "renamed")


def test_parent_deleted_after_concurrent_child_edit(ana):
    lid = make_list(ana)
    pid, (k0, _) = project(ana, lid)
    change(ana, pid, 2000, deleted=True)
    change(ana, k0, 2500, text="late edit")  # an edit of a deleted subtask is still accepted
    assert item_of(ana, k0)["text"] == "late edit"


def test_live_update_on_cascade(tc, login):
    ana, ben = login("ana"), login("ben")
    a, b = make_list(ana), make_list(ana, name="other")
    ana.post(f"/api/lists/{a}/members", {"username": "ben"})
    pid, _ = project(ana, a)

    async def go():
        async with Stream(tc.app, ben.token) as sb:
            await sb.event()
            await run_in_thread(lambda: change(ana, pid, 5000, deleted=True))
            assert "event: changed" in await sb.event()

    asyncio.run(go())
