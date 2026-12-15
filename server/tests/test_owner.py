import pytest
from conftest import make_item, make_list

from todo_server import admin, db


def uid_of(conn, name):
    return db.get_user_by_name(conn, name)["id"]


def make_admin(conn, name="ana"):
    db.set_admin(conn, uid_of(conn, name), True)


@pytest.fixture
def owned(conn):
    """ben is owned by ana."""
    db.set_owner(conn, uid_of(conn, "ben"), uid_of(conn, "ana"))


def test_sync_push_list_reaches_owner(tc, conn, owned, ana, ben):
    lid = make_list(ben, name="Bot list")
    lst = next(x for x in ana.sync(since=0)["lists"] if x["id"] == lid)
    assert sorted(lst["members"]) == sorted([ana.user["id"], ben.user["id"]])
    iid = make_item(ben, lid)
    assert any(i["id"] == iid for i in ana.sync(since=0)["items"])


def test_rest_create_list_reaches_owner(tc, conn, owned, ana, ben):
    r = ben.post("/api/lists", {"name": "Garden", "kind": "tasks"})
    assert r.status_code == 200
    assert ana.user["id"] in r.json()["members"]
    assert r.json()["id"] in [x["id"] for x in ana.sync()["lists"]]


def test_sharing_owned_user_into_other_list_adds_owner(tc, conn, owned, ana, ben, login):
    cy = login("cy")
    lid = make_list(cy, name="Cy list")
    assert lid not in ana.sync()["list_ids"]
    r = cy.post(f"/api/lists/{lid}/members", {"username": "ben"})
    assert sorted(r.json()["members"]) == sorted([cy.user["id"], ben.user["id"], ana.user["id"]])
    assert lid in ana.sync()["list_ids"]


def test_incremental_pull_sees_owner_join(tc, conn, owned, ana, ben, login):
    cy = login("cy")
    lid = make_list(cy)
    make_item(cy, lid)
    since = max(x["rev"] for x in ana.sync()["lists"])
    cy.post(f"/api/lists/{lid}/members", {"username": "ben"})
    got = ana.sync(since=since)
    assert lid in [x["id"] for x in got["lists"]]
    assert got["items"]


def test_default_inbox_shared_and_renamed(tc, conn, ana, ben):
    inbox = ben.sync()["lists"][0]
    assert inbox["name"] == "Inbox"
    db.set_owner(conn, ben.user["id"], ana.user["id"])
    mine = {x["id"]: x for x in ana.sync()["lists"]}
    assert mine[inbox["id"]]["name"] == "ben inbox"
    assert ben.user["id"] in mine[inbox["id"]]["members"]
    assert next(x for x in ben.sync()["lists"] if x["id"] == inbox["id"])["name"] == "ben inbox"


def test_renamed_inbox_is_not_renamed_again(tc, conn, ana, ben):
    inbox = ben.sync()["lists"][0]
    ben.patch(f"/api/lists/{inbox['id']}", {"name": "Mine"})
    db.set_owner(conn, ben.user["id"], ana.user["id"])
    assert next(x for x in ana.sync()["lists"] if x["id"] == inbox["id"])["name"] == "Mine"


def test_add_user_with_owner(conn):
    new = db.add_user(conn, "bot", "pw", "Agent", owner_id=uid_of(conn, "ana"))
    rows = conn.execute(
        "SELECT l.name, l.id FROM lists l JOIN list_members m ON m.list_id = l.id WHERE m.user_id = ?", (new,)
    ).fetchall()
    assert [r["name"] for r in rows] == ["Agent inbox"]
    assert db.members_of(conn, rows[0]["id"]) == [uid_of(conn, "ana"), new]


def test_owner_cannot_be_removed_by_owned_user(tc, conn, owned, ana, ben):
    lid = make_list(ben)
    assert ben.delete(f"/api/lists/{lid}/members/{ana.user['id']}").status_code == 403
    assert lid in ana.sync()["list_ids"]


def test_third_user_cannot_remove_owner(tc, conn, owned, ana, ben, login):
    cy = login("cy")
    lid = make_list(cy)
    cy.post(f"/api/lists/{lid}/members", {"username": "ben"})
    assert cy.delete(f"/api/lists/{lid}/members/{ana.user['id']}").status_code == 403
    # Once the owned user is gone, the owner may be removed.
    assert cy.delete(f"/api/lists/{lid}/members/{ben.user['id']}").status_code == 200
    assert cy.delete(f"/api/lists/{lid}/members/{ana.user['id']}").status_code == 200


def test_owner_can_leave(tc, conn, owned, ana, ben):
    lid = make_list(ben)
    r = ana.delete(f"/api/lists/{lid}/members/{ana.user['id']}")
    assert r.status_code == 200
    assert ana.user["id"] not in r.json()["members"]
    assert lid not in ana.sync()["list_ids"]


def test_set_owner_refusals(conn):
    a, b, c = (uid_of(conn, n) for n in ("ana", "ben", "cy"))
    with pytest.raises(ValueError, match="themselves"):
        db.set_owner(conn, a, a)
    db.set_owner(conn, b, a)
    with pytest.raises(ValueError, match="cycle"):
        db.set_owner(conn, a, b)
    db.set_owner(conn, c, b)
    with pytest.raises(ValueError, match="cycle"):
        db.set_owner(conn, a, c)
    with pytest.raises(ValueError, match="no such owner"):
        db.set_owner(conn, a, 999)


def test_chain_adds_all_owners(conn):
    a, b, c = (uid_of(conn, n) for n in ("ana", "ben", "cy"))
    db.set_owner(conn, b, a)
    db.set_owner(conn, c, b)
    lid = db.create_list(conn, "X", "tasks", [c])
    assert sorted(db.members_of(conn, lid)) == sorted([a, b, c])


def test_clear_owner_stops_adding(conn):
    a, b = uid_of(conn, "ana"), uid_of(conn, "ben")
    db.set_owner(conn, b, a)
    db.set_owner(conn, b, None)
    assert conn.execute("SELECT owner_id FROM users WHERE id = ?", (b,)).fetchone()[0] is None
    lid = db.create_list(conn, "Y", "tasks", [b])
    assert db.members_of(conn, lid) == [b]


def test_admin_endpoint(tc, conn, login):
    make_admin(conn)
    ana = login("ana")
    ben_id = uid_of(conn, "ben")
    r = ana.post(f"/api/admin/users/{ben_id}/owner", {"owner_id": ana.user["id"]})
    assert r.status_code == 200 and r.json()["owner_id"] == ana.user["id"]
    assert ana.post(f"/api/admin/users/{ben_id}/owner", {"owner_id": ben_id}).status_code == 400
    assert ana.post(f"/api/admin/users/{ana.user['id']}/owner", {"owner_id": ben_id}).status_code == 400
    assert ana.post(f"/api/admin/users/{ben_id}/owner", {"owner_id": 999}).status_code == 404
    assert ana.post("/api/admin/users/999/owner", {"owner_id": None}).status_code == 404
    r = ana.post(f"/api/admin/users/{ben_id}/owner", {"owner_id": None})
    assert r.json()["owner_id"] is None
    assert login("ben").post(f"/api/admin/users/{ben_id}/owner", {"owner_id": None}).status_code == 403


def test_cli_set_owner(env, monkeypatch):
    _, conn, tmp_path = env
    monkeypatch.setenv("TODO_DB", str(tmp_path / "t.db"))
    admin.main(["set-owner", "ben", "ana"])
    assert db.get_user_by_name(conn, "ben")["owner_id"] == uid_of(conn, "ana")
    with pytest.raises(SystemExit, match="cycle"):
        admin.main(["set-owner", "ana", "ben"])
    with pytest.raises(SystemExit, match="themselves"):
        admin.main(["set-owner", "ana", "ana"])
    admin.main(["set-owner", "ben", "--clear"])
    assert db.get_user_by_name(conn, "ben")["owner_id"] is None


def test_migration_adds_owner_column(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("ALTER TABLE users DROP COLUMN owner_id")
    conn.close()
    db.init_db(path)
    db.init_db(path)
    conn = db.connect(path)
    assert "owner_id" in {r[1] for r in conn.execute("PRAGMA table_info(users)")}
