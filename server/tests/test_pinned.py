"""Per-user pinned lists and their order."""

import sqlite3

from conftest import make_list

from todo_server import db


def _list(c, lid, since=0):
    return next(x for x in c.sync(since=since)["lists"] if x["id"] == lid)


def _ch(lid, ts, **fields):
    return {"entity": "list", "id": lid, "ts": ts, "fields": fields}


def test_migration_defaults_pinned(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """CREATE TABLE list_members (list_id TEXT NOT NULL, user_id INTEGER NOT NULL,
           PRIMARY KEY (list_id, user_id));
           INSERT INTO list_members VALUES ('l1', 1);"""
    )
    conn.close()
    db.init_db(path)
    c = db.connect(path)
    r = c.execute("SELECT pinned, pin_pos FROM list_members").fetchone()
    assert (r["pinned"], r["pin_pos"]) == (1, None)


def test_creator_pinned_and_roundtrip(ana):
    lid = make_list(ana)
    assert _list(ana, lid)["pinned"] is True
    assert _list(ana, lid)["pin_pos"] is None
    assert not ana.sync([_ch(lid, 2000, pinned=False, pin_pos=2.5)])["rejected"]
    got = _list(ana, lid)
    assert got["pinned"] is False and got["pin_pos"] == 2.5
    ana.sync([_ch(lid, 3000, pin_pos=None)])
    assert _list(ana, lid)["pin_pos"] is None


def test_isolation_between_members(ana, ben):
    lid = make_list(ana)
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    assert _list(ben, lid)["pinned"] is False  # added by someone else
    ben.sync([_ch(lid, 2000, pinned=True, pin_pos=7)])
    assert _list(ben, lid)["pinned"] is True
    ana.sync([_ch(lid, 3000, pinned=False)])
    assert _list(ana, lid)["pinned"] is False
    assert _list(ben, lid)["pinned"] is True and _list(ben, lid)["pin_pos"] == 7
    assert _list(ana, lid)["name"] == "L"  # the shared list is untouched


def test_rev_bump_reaches_own_pull(ana):
    lid = make_list(ana)
    since = ana.sync()["cursor"]
    ana.sync([_ch(lid, 2000, pinned=False)])
    pulled = ana.sync(since=since)["lists"]
    assert [x["id"] for x in pulled] == [lid] and pulled[0]["pinned"] is False


def test_lww_and_validation(ana):
    lid = make_list(ana)
    ana.sync([_ch(lid, 5000, pinned=False)])
    ana.sync([_ch(lid, 4000, pinned=True)])  # older: ignored
    assert _list(ana, lid)["pinned"] is False
    for bad in ({"pinned": 1}, {"pinned": "x"}, {"pin_pos": "a"}, {"pin_pos": True}):
        assert ana.sync([_ch(lid, 6000, **bad)])["rejected"]


def test_rest_patch_and_new_defaults(ana, ben, conn):
    lid = make_list(ana)
    r = ana.patch(f"/api/lists/{lid}", {"pinned": False, "pin_pos": 3})
    assert r.json()["pinned"] is False and r.json()["pin_pos"] == 3
    assert ana.patch(f"/api/lists/{lid}", {"pinned": "no"}).status_code == 422
    assert ana.get("/api/lists").json()[0]["pinned"] is False
    ana_id, ben_id = ana.user["id"], ben.user["id"]
    l2 = db.create_list(conn, "X", "tasks", [ana_id])  # admin create-list --members
    assert db.member_row(conn, l2, ana_id)["pinned"] == 0
    db.set_owner(conn, ben_id, ana_id)
    rows = conn.execute(
        "SELECT list_id FROM list_members WHERE user_id = ? AND list_id IN "
        "(SELECT list_id FROM list_members WHERE user_id = ?)",
        (ben_id, ana_id),
    ).fetchall()
    assert rows
    for (inbox,) in rows:
        assert db.member_row(conn, inbox, ben_id)["pinned"] == 1
        assert db.member_row(conn, inbox, ana_id)["pinned"] == 0
