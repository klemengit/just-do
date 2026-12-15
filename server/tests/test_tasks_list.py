"""The private Tasks list per user, and the lists-wizard setting."""

import threading

from conftest import make_item

from todo_server import db


def test_tasks_list_created_on_first_use(ana):
    assert ana.get("/api/me").json()["tasks_id"] is None
    assert ana.sync()["tasks_id"] is None
    r = ana.post("/api/me/tasks")
    assert r.status_code == 200, r.text
    lst = r.json()
    assert lst["name"] == "Tasks" and lst["kind"] == "tasks" and lst["members"] == [ana.user["id"]]
    assert ana.get("/api/me").json()["tasks_id"] == lst["id"]
    res = ana.sync()
    assert res["tasks_id"] == lst["id"]
    assert lst["id"] in [x["id"] for x in res["lists"]]


def test_tasks_list_idempotent(ana):
    a = ana.post("/api/me/tasks").json()["id"]
    b = ana.post("/api/me/tasks").json()["id"]
    assert a == b
    names = [x["name"] for x in ana.sync()["lists"] if not x["deleted"]]
    assert names.count("Tasks") == 1


def test_tasks_list_two_devices_at_once(tc, conn, login):
    """Two devices asking at the same moment still get one list."""
    a1, a2 = login("ana"), login("ana")
    out = []
    ts = [threading.Thread(target=lambda c=c: out.append(c.post("/api/me/tasks").json()["id"])) for c in (a1, a2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(set(out)) == 1
    uid = a1.user["id"]
    n = conn.execute(
        """SELECT COUNT(*) FROM lists l JOIN list_members m ON m.list_id = l.id
           WHERE m.user_id = ? AND l.name = 'Tasks'""",
        (uid,),
    ).fetchone()[0]
    assert n == 1


def test_tasks_list_private(ana, ben):
    lid = ana.post("/api/me/tasks").json()["id"]
    assert ben.post("/api/me/tasks").json()["id"] != lid
    assert lid not in [x["id"] for x in ben.sync()["lists"]]
    r = ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    assert r.status_code == 422
    assert next(x for x in ana.sync()["lists"] if x["id"] == lid)["members"] == [ana.user["id"]]


def test_tasks_list_cannot_be_deleted(ana):
    lid = ana.post("/api/me/tasks").json()["id"]
    assert ana.delete(f"/api/lists/{lid}").status_code == 422
    res = ana.sync([{"entity": "list", "id": lid, "ts": db.now_ms() + 10, "fields": {"deleted": True}}])
    assert res["rejected"] == [{"id": lid, "reason": "the Tasks list cannot be deleted"}]


def test_tasks_list_items_move_in(ana):
    """Clarify moves an inbox item into Tasks: an ordinary list_id change."""
    inbox = ana.get("/api/me").json()["inbox_id"]
    tasks = ana.post("/api/me/tasks").json()["id"]
    iid = make_item(ana, inbox, "call Ana")
    res = ana.sync([{"entity": "item", "id": iid, "ts": db.now_ms(), "fields": {"list_id": tasks, "kind": "reference", "area": "work"}}])
    it = next(x for x in res["items"] if x["id"] == iid)
    assert (it["list_id"], it["kind"], it["area"]) == (tasks, "reference", "work")


def test_tasks_list_replaced_when_gone(ana, conn):
    lid = ana.post("/api/me/tasks").json()["id"]
    with db.tx(conn):
        conn.execute("UPDATE lists SET deleted = 1 WHERE id = ?", (lid,))
    new = ana.post("/api/me/tasks").json()["id"]
    assert new != lid
    assert ana.get("/api/me").json()["tasks_id"] == new


def test_owned_user_tasks_list_named(conn, login):
    ana = db.get_user_by_name(conn, "ana")
    cy = db.get_user_by_name(conn, "cy")
    db.set_owner(conn, cy["id"], ana["id"])
    lid = login("cy").post("/api/me/tasks").json()
    assert lid["name"] == "cy tasks"
    assert sorted(lid["members"]) == sorted([ana["id"], cy["id"]])


def test_lists_wizard_setting(ana):
    me = ana.get("/api/me").json()
    assert me["lists_wizard_at"] is None
    r = ana.patch("/api/me", {"lists_wizard_at": 1790000000000})
    assert r.status_code == 200 and r.json()["lists_wizard_at"] == 1790000000000
    assert ana.sync()["lists_wizard_at"] == 1790000000000
    assert ana.patch("/api/me", {"lists_wizard_at": -1}).status_code == 422
    assert ana.patch("/api/me", {"lists_wizard_at": "yes"}).status_code == 422
    assert ana.patch("/api/me", {"lists_wizard_at": None}).json()["lists_wizard_at"] is None


def test_tasks_endpoint_on_public_allowlist():
    from todo_server import gate

    assert any("POST" in m and p.fullmatch("/api/me/tasks") for m, p in gate.PUBLIC_API)
