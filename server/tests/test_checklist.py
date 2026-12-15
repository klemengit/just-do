"""Checklist flag: a synced boolean on lists, independent of kind."""

import sqlite3

from conftest import make_list, uid

from todo_server import db


def test_default_false_create_and_patch(ana):
    lid = make_list(ana)
    assert ana.get("/api/lists").json()[0]["checklist"] is False
    r = ana.post("/api/lists", {"name": "Pack", "kind": "shopping", "checklist": True})
    assert r.status_code == 200 and r.json()["checklist"] is True and r.json()["kind"] == "shopping"
    r = ana.patch(f"/api/lists/{lid}", {"checklist": True})
    assert r.json()["checklist"] is True and r.json()["name"] == "L"
    r = ana.patch(f"/api/lists/{lid}", {"checklist": False})
    assert r.json()["checklist"] is False


def test_validation(ana):
    lid = make_list(ana)
    for bad in (1, "yes", None):
        assert ana.patch(f"/api/lists/{lid}", {"checklist": bad}).status_code == 422
    assert ana.post("/api/lists", {"name": "G", "kind": "tasks", "checklist": 1}).status_code == 422
    ch = {"entity": "list", "id": lid, "ts": 10**13, "fields": {"checklist": 1}}
    assert ana.sync([ch])["rejected"]


def test_sync_create_and_lww(ana):
    lid = uid()
    ch = {"entity": "list", "id": lid, "ts": 1000, "fields": {"name": "S", "kind": "tasks", "checklist": True}}
    assert not ana.sync([ch])["rejected"]
    assert {x["id"]: x for x in ana.sync()["lists"]}[lid]["checklist"] is True
    off = {"entity": "list", "id": lid, "ts": 2000, "fields": {"checklist": False}}
    stale = {"entity": "list", "id": lid, "ts": 1500, "fields": {"checklist": True}}
    ana.sync([off, stale])
    assert {x["id"]: x for x in ana.sync()["lists"]}[lid]["checklist"] is False


def test_migration_adds_column(tmp_path):
    p = tmp_path / "old.db"
    db.init_db(p)
    c = sqlite3.connect(p)
    c.execute("ALTER TABLE lists DROP COLUMN checklist")
    c.commit()
    c.close()
    db.init_db(p)
    c = sqlite3.connect(p)
    assert "checklist" in {r[1] for r in c.execute("PRAGMA table_info(lists)")}
