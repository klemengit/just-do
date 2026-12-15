"""List colour: a synced field like name."""

import sqlite3

from conftest import make_list, uid

from todo_server import db


def test_color_default_null_and_patch(ana):
    lid = make_list(ana)
    assert ana.get("/api/lists").json()[0]["color"] is None
    r = ana.patch(f"/api/lists/{lid}", {"color": 3})
    assert r.status_code == 200 and r.json()["color"] == 3 and r.json()["name"] == "L"
    r = ana.patch(f"/api/lists/{lid}", {"color": None})
    assert r.json()["color"] is None and r.json()["name"] == "L"
    r = ana.patch(f"/api/lists/{lid}", {"name": "New"})
    assert r.json()["name"] == "New"


def test_color_validation(ana):
    lid = make_list(ana)
    for bad in (8, -1, "x", True, 1.5):
        assert ana.patch(f"/api/lists/{lid}", {"color": bad}).status_code == 422
    assert ana.patch(f"/api/lists/{lid}", {}).status_code == 422
    assert ana.post("/api/lists", {"name": "G", "kind": "tasks", "color": 9}).status_code == 422
    ch = {"entity": "list", "id": lid, "ts": 10**13, "fields": {"color": 99}}
    assert ana.sync([ch])["rejected"]


def test_create_with_color(ana):
    r = ana.post("/api/lists", {"name": "G", "kind": "tasks", "color": 5})
    assert r.json()["color"] == 5
    r = ana.post("/api/lists", {"name": "H", "kind": "tasks"})
    assert r.json()["color"] is None


def test_color_sync_lww_and_pull(ana, ben):
    lid = make_list(ana)
    assert ana.post(f"/api/lists/{lid}/members", {"username": "ben"}).status_code == 200
    base = 10**13

    def ch(ts, c):
        return {"entity": "list", "id": lid, "ts": ts, "fields": {"color": c}}

    assert not ana.sync([ch(base + 5, 2)])["rejected"]
    ben.sync([ch(base + 1, 6)])  # older: loses
    got = {x["id"]: x for x in ben.sync()["lists"]}[lid]
    assert got["color"] == 2
    ben.sync([ch(base + 9, None)])  # newer: clears
    got = {x["id"]: x for x in ana.sync()["lists"]}[lid]
    assert got["color"] is None


def test_color_on_sync_create(ana):
    lid = uid()
    ch = {"entity": "list", "id": lid, "ts": 1000, "fields": {"name": "S", "kind": "tasks", "color": 4}}
    assert not ana.sync([ch])["rejected"]
    assert {x["id"]: x for x in ana.sync()["lists"]}[lid]["color"] == 4


def test_migration_adds_column(tmp_path):
    p = tmp_path / "old.db"
    db.init_db(p)
    c = sqlite3.connect(p)
    c.execute("ALTER TABLE lists DROP COLUMN color")
    c.commit()
    c.close()
    db.init_db(p)
    c = sqlite3.connect(p)
    assert "color" in {r[1] for r in c.execute("PRAGMA table_info(lists)")}
