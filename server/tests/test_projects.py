"""GTD projects: kind, name, goal, parallel and area on items, the first-subtask rule and the migration."""

import json

from conftest import make_item, make_list

from todo_server import db


def item_of(c, iid):
    return next(i for i in c.sync()["items"] if i["id"] == iid)


def change(c, iid, ts, **fields):
    return c.sync([{"entity": "item", "id": iid, "ts": ts, "fields": fields}])


def test_defaults_for_old_clients(ana, ben):
    lid = make_list(ana)
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    iid = make_item(ana, lid, "plain")  # an old client sends none of the new fields
    got = item_of(ben, iid)
    assert (got["kind"], got["name"], got["goal"], got["parallel"], got["area"]) == ("task", None, None, False, None)


def test_fields_sync_and_merge_per_field(ana, ben):
    lid = make_list(ana)
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    iid = make_item(ana, lid, "Ship v2", kind="project", name="  v2  ", goal="Released", parallel=True, area="work")
    got = item_of(ben, iid)
    assert (got["kind"], got["name"], got["goal"], got["parallel"], got["area"]) == ("project", "v2", "Released", True, "work")
    change(ana, iid, 3000, goal="Released and announced")
    change(ben, iid, 2000, goal="older", name="Version 2")  # goal loses to the newer write, name wins
    got = item_of(ana, iid)
    assert got["goal"] == "Released and announced" and got["name"] == "Version 2"
    change(ana, iid, 4000, name="", goal=None, area="  ")  # empty clears
    got = item_of(ana, iid)
    assert (got["name"], got["goal"], got["area"]) == (None, None, None)


def test_validation(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    for bad in ({"kind": "folder"}, {"kind": None}, {"parallel": "yes"}, {"parallel": None}, {"name": 5},
                {"name": "x" * 201}, {"goal": "x" * 2001}, {"area": "x" * 41}):
        r = change(ana, iid, 2000, **bad)
        assert r["rejected"] == [{"id": iid, "reason": f"invalid value for {next(iter(bad))}"}], bad
    # The list's own "name" and "kind" rules are untouched.
    r = ana.sync([{"entity": "list", "id": lid, "ts": 2000, "fields": {"kind": "project"}}])
    assert r["rejected"] == [{"id": lid, "reason": "invalid value for kind"}]


def test_rest_create_and_patch(ana):
    lid = make_list(ana)
    r = ana.post("/api/items", {"id": "00000000-0000-4000-8000-000000000009", "list_id": lid, "text": "Garden",
                                "kind": "project", "goal": "Beds ready for spring", "parallel": True})
    assert r.status_code == 200 and r.json()["kind"] == "project" and r.json()["parallel"] is True
    iid = r.json()["id"]
    r = ana.patch(f"/api/items/{iid}", {"name": "Garden", "parallel": False, "area": "personal"})
    assert (r.json()["name"], r.json()["parallel"], r.json()["area"]) == ("Garden", False, "personal")
    assert ana.patch(f"/api/items/{iid}", {"kind": "folder"}).status_code == 422
    assert ana.patch(f"/api/items/{iid}", {"kind": None}).status_code == 422
    assert ana.patch(f"/api/items/{iid}", {"parallel": None}).status_code == 422
    r = ana.patch(f"/api/items/{iid}", {"goal": None})
    assert r.json()["goal"] is None


def tasks_list(c):
    return c.post("/api/me/tasks").json()["id"]


def test_first_subtask_makes_a_project(ana):
    lid = tasks_list(ana)
    pid = make_item(ana, lid, "Refactor sync")
    make_item(ana, lid, "write migration", ts=1100, parent_id=pid)
    got = item_of(ana, pid)
    assert got["kind"] == "project" and got["name"] == "Refactor sync"
    # Making an existing task a subtask counts too, and an existing name is kept.
    q = make_item(ana, lid, "Garden", name="Spring garden")
    k = make_item(ana, lid, "dig")
    change(ana, k, 2000, parent_id=q)
    got = item_of(ana, q)
    assert got["kind"] == "project" and got["name"] == "Spring garden"


def test_first_subtask_by_rest(ana):
    lid = tasks_list(ana)
    pid = make_item(ana, lid, "Taxes")
    r = ana.post("/api/items", {"id": "00000000-0000-4000-8000-00000000000a", "list_id": lid, "text": "forms", "parent_id": pid})
    assert r.status_code == 200
    got = item_of(ana, pid)
    assert got["kind"] == "project" and got["name"] == "Taxes"


def test_subtasks_in_other_lists_stay_plain(ana, ben):
    """Shopping, checklists and shared lists keep plain subtasks: the parent does not become a project."""
    lid = make_list(ana, name="Packing")
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    pid = make_item(ana, lid, "Clothes")
    kid = make_item(ana, lid, "socks", ts=1100, parent_id=pid)
    assert item_of(ben, kid)["parent_id"] == pid
    assert (item_of(ana, pid)["kind"], item_of(ana, pid)["name"]) == ("task", None)
    k2 = make_item(ana, lid, "shirts")
    change(ana, k2, 2000, parent_id=pid)
    assert item_of(ana, pid)["kind"] == "task"
    # The Inbox counts as own work: there the rule still applies.
    inbox = ana.get("/api/me").json()["inbox_id"]
    q = make_item(ana, inbox, "Plan trip")
    make_item(ana, inbox, "book", ts=1100, parent_id=q)
    assert item_of(ana, q)["kind"] == "project"


def test_a_reference_cannot_have_subtasks(ana):
    lid = make_list(ana)
    ref = make_item(ana, lid, "Wifi password", kind="reference")
    kid = make_item(ana, lid, "k", parent_id=ref)
    assert item_of(ana, kid)["parent_id"] is None
    assert item_of(ana, ref)["kind"] == "reference"


def test_project_stays_a_project_without_steps(ana):
    lid = tasks_list(ana)
    pid = make_item(ana, lid, "P")
    kid = make_item(ana, lid, "k", ts=1100, parent_id=pid)
    change(ana, kid, 2000, deleted=True)
    assert item_of(ana, pid)["kind"] == "project"


def test_migration_turns_tasks_with_subtasks_into_projects(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    conn = db.connect(path)
    uid = db.add_user(conn, "ana", "pw")
    lid = "l1"
    conn.execute("INSERT INTO lists (id, name, position, rev) VALUES ('l1', 'L', 0, 1)")

    def add(iid, text, parent=None, deleted=0):
        conn.execute(
            "INSERT INTO items (id, list_id, text, position, created_by, created_at, rev, parent_id, deleted)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (iid, lid, text, 0, uid, 0, 1, parent, deleted),
        )

    add("p", "Refactor sync")
    add("k", "write migration", "p")
    add("q", "Only a deleted subtask")
    add("qk", "gone", "q", deleted=1)
    add("t", "Plain task")
    # An old database: the columns do not exist yet.
    for col in ("kind", "name", "goal", "parallel", "area"):
        conn.execute(f"ALTER TABLE items DROP COLUMN {col}")
    conn.close()
    db.init_db(path)
    conn = db.connect(path)
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM items")}
    assert (rows["p"]["kind"], rows["p"]["name"]) == ("project", "Refactor sync")
    assert rows["p"]["rev"] > 1 and set(json.loads(rows["p"]["field_ts"])) >= {"kind", "name"}
    assert rows["k"]["kind"] == "task" and rows["q"]["kind"] == "task" and rows["t"]["kind"] == "task"
    assert rows["t"]["parallel"] == 0 and rows["t"]["name"] is None
    # Idempotent: a second run changes nothing.
    assert db.migrate_projects(conn) == 0
    db.init_db(path)
    assert conn.execute("SELECT rev FROM items WHERE id = 'p'").fetchone()[0] == rows["p"]["rev"]
