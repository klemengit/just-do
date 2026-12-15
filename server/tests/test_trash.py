"""Trash: deleted_at, restore, purge of records deleted long ago."""

import json
import sqlite3

from conftest import make_item, make_list

from todo_server import db


def _item(c, iid):
    return next(x for x in c.sync()["items"] if x["id"] == iid)


def _list(c, lid):
    return next(x for x in c.sync()["lists"] if x["id"] == lid)


def _ch(entity, rid, ts, **fields):
    return {"entity": entity, "id": rid, "ts": ts, "fields": fields}


def test_deleted_at_set_and_cleared(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    assert _item(ana, iid)["deleted_at"] is None
    ana.sync([_ch("item", iid, 5000, deleted=True)])
    assert _item(ana, iid)["deleted_at"] == 5000
    ana.sync([_ch("item", iid, 4000, deleted=False)])  # older write loses
    assert _item(ana, iid)["deleted_at"] == 5000
    ana.sync([_ch("item", iid, 6000, deleted=False)])
    got = _item(ana, iid)
    assert got["deleted"] is False and got["deleted_at"] is None

    ana.sync([_ch("list", lid, 7000, deleted=True)])
    assert _list(ana, lid)["deleted_at"] == 7000
    ana.sync([_ch("list", lid, 8000, deleted=False)])
    assert _list(ana, lid)["deleted_at"] is None


def test_created_deleted_has_deleted_at(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, ts=3000, deleted=True)
    assert _item(ana, iid)["deleted_at"] == 3000


def test_migration_backfills_deleted_at(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("ALTER TABLE items DROP COLUMN deleted_at")
    c.execute("ALTER TABLE lists DROP COLUMN deleted_at")
    c.execute("INSERT INTO lists (id, name, position, deleted, rev, field_ts) VALUES ('l', 'L', 1, 1, 1, ?)",
              (json.dumps({"deleted": 4242}),))
    c.execute(
        """INSERT INTO items (id, list_id, text, position, deleted, created_by, created_at, rev, field_ts)
           VALUES ('i', 'l', 'x', 1, 1, 1, 10, 1, ?)""",
        (json.dumps({"deleted": 5555}),),
    )
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT deleted_at FROM lists").fetchone()[0] == 4242
    assert c.execute("SELECT deleted_at, rev FROM items").fetchone()[0] == 5555


def test_purge_keeps_recent_and_live(ana, conn):
    old = db.now_ms() - db.TRASH_MS - 1000
    recent = db.now_ms() - 1000
    lid = make_list(ana)
    gone = make_item(ana, lid, "gone")
    fresh = make_item(ana, lid, "fresh")
    live = make_item(ana, lid, "live")
    ana.sync([_ch("item", gone, old, deleted=True), _ch("item", fresh, recent, deleted=True)])
    dead = make_list(ana, name="dead")
    inside = make_item(ana, dead, "inside")  # not deleted itself, goes with its list
    ana.sync([_ch("list", dead, old, deleted=True)])
    kept = make_list(ana, name="kept")
    ana.sync([_ch("list", kept, recent, deleted=True)])

    assert db.purge_deleted(conn) == (2, 1)
    ids = {r[0] for r in conn.execute("SELECT id FROM items")}
    assert ids == {fresh, live}
    assert {r[0] for r in conn.execute("SELECT id FROM lists WHERE deleted = 1")} == {kept}
    assert conn.execute("SELECT COUNT(*) FROM list_members WHERE list_id = ?", (dead,)).fetchone()[0] == 0
    assert inside not in ids
    assert db.purge_deleted(conn) == (0, 0)


def test_restore_item_in_deleted_list(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    ana.sync([_ch("item", iid, 2000, deleted=True), _ch("list", lid, 2000, deleted=True)])
    # Restore: the client writes the item and its list.
    ana.sync([_ch("item", iid, 3000, deleted=False), _ch("list", lid, 3000, deleted=False)])
    got = ana.sync()
    assert next(x for x in got["lists"] if x["id"] == lid)["deleted"] is False
    it = next(x for x in got["items"] if x["id"] == iid)
    assert it["deleted"] is False and it["deleted_at"] is None


def test_shared_member_sees_deleted_at(ana, ben):
    lid = make_list(ana)
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    iid = make_item(ana, lid)
    ana.sync([_ch("item", iid, 9000, deleted=True)])
    assert _item(ben, iid)["deleted_at"] == 9000
