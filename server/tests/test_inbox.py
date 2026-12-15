from conftest import make_list

from todo_server import db


def test_user_points_at_inbox(ana):
    inbox = ana.get("/api/lists").json()[0]
    assert ana.get("/api/me").json()["inbox_id"] == inbox["id"]
    assert ana.sync()["inbox_id"] == inbox["id"]


def test_inbox_survives_rename(ana):
    inbox = ana.get("/api/lists").json()[0]
    ana.patch(f"/api/lists/{inbox['id']}", {"name": "Mine"})
    assert ana.get("/api/me").json()["inbox_id"] == inbox["id"]


def test_delete_inbox_rejected_rest(ana):
    inbox = ana.get("/api/lists").json()[0]
    assert ana.delete(f"/api/lists/{inbox['id']}").status_code == 422
    assert [x["id"] for x in ana.get("/api/lists").json()] == [inbox["id"]]


def test_delete_inbox_rejected_sync(ana):
    inbox = ana.get("/api/lists").json()[0]
    ch = {"entity": "list", "id": inbox["id"], "ts": db.now_ms() + 10, "fields": {"deleted": True}}
    res = ana.sync([ch])
    assert res["rejected"] == [{"id": inbox["id"], "reason": "an inbox cannot be deleted"}]
    assert not next(x for x in res["lists"] if x["id"] == inbox["id"])["deleted"]


def test_other_lists_still_deletable(ana):
    lid = make_list(ana, name="Extra")
    assert ana.delete(f"/api/lists/{lid}").status_code == 200


def test_migration_backfills_inbox_id(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    conn = db.connect(path)
    a = db.add_user(conn, "ana", "pw-ana-123456")
    inbox = conn.execute("SELECT inbox_id FROM users WHERE id = ?", (a,)).fetchone()[0]
    assert inbox
    # An old database: no column, the Inbox found by its name.
    conn.execute("ALTER TABLE users DROP COLUMN inbox_id")
    conn.close()
    db.init_db(path)
    conn = db.connect(path)
    assert db.inbox_of(conn, a) == inbox
