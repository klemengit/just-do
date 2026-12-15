import sqlite3

import pytest
from pywebpush import WebPushException

from conftest import make_item, make_list
from todo_server import db, push

SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "P", "auth": "A"}}


class Resp:
    def __init__(self, code):
        self.status_code = code


def item_row(conn, iid):
    return conn.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()


def test_migration_adds_columns_to_existing_db(tmp_path):
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.executescript(
        """CREATE TABLE items (id TEXT PRIMARY KEY, list_id TEXT NOT NULL, text TEXT NOT NULL, store TEXT,
           notes TEXT NOT NULL DEFAULT '', done INTEGER NOT NULL DEFAULT 0, done_at INTEGER, due TEXT,
           position REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0, created_by INTEGER NOT NULL,
           created_at INTEGER NOT NULL, rev INTEGER NOT NULL, field_ts TEXT NOT NULL DEFAULT '{}');
           INSERT INTO items (id, list_id, text, position, created_by, created_at, rev)
           VALUES ('i1', 'l1', 'old item', 1, 1, 1, 1);"""
    )
    c.commit()
    c.close()
    db.init_db(path)
    db.init_db(path)  # idempotent
    conn = db.connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    assert {"remind_at", "reminded_at"} <= cols
    row = item_row(conn, "i1")
    assert row["text"] == "old item" and row["remind_at"] is None
    assert db.item_json(row)["remind_at"] is None


def test_vapid_key_created_once_mode_600(tmp_path):
    p = tmp_path / "vapid.json"
    _, k1 = push.load_vapid(p)
    _, k2 = push.load_vapid(p)
    assert k1 == k2 and len(k1) == 87
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_push_key_endpoint(tc, ana):
    assert ana.get("/api/push/key").json()["key"]
    assert tc.get("/api/push/key").status_code == 401


def test_sync_roundtrip_remind_at(ana, ben):
    lid = make_list(ana)
    iid = make_item(ana, lid, remind_at="2030-01-01T09:00:00+01:00")
    r = ana.sync()
    it = next(i for i in r["items"] if i["id"] == iid)
    assert it["remind_at"] == "2030-01-01T08:00:00Z"
    r = ana.sync([{"entity": "item", "id": iid, "ts": 2000, "fields": {"remind_at": None}}])
    assert next(i for i in r["items"] if i["id"] == iid)["remind_at"] is None
    # older write loses (last writer wins per field)
    r = ana.sync([{"entity": "item", "id": iid, "ts": 1500, "fields": {"remind_at": "2030-01-01T08:00:00Z"}}])
    assert next(i for i in r["items"] if i["id"] == iid)["remind_at"] is None


@pytest.mark.parametrize("bad", ["tomorrow", "2030-01-01T09:00:00", 5, True])
def test_remind_at_validation(ana, bad):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    r = ana.sync([{"entity": "item", "id": iid, "ts": 2000, "fields": {"remind_at": bad}}])
    assert r["rejected"] and "remind_at" in r["rejected"][0]["reason"]


def test_subscribe_unsubscribe(tc, conn, ana, ben):
    assert ana.post("/api/push/subscribe", SUB).status_code == 200
    ana.post("/api/push/subscribe", SUB)  # endpoint unique
    assert conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 1
    # another user cannot remove it
    tc.request("DELETE", "/api/push/subscribe", json={"endpoint": SUB["endpoint"]}, headers=ben.h)
    assert conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 1
    r = tc.request("DELETE", "/api/push/subscribe", json={"endpoint": SUB["endpoint"]}, headers=ana.h)
    assert r.status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 0
    assert tc.post("/api/push/subscribe", json=SUB).status_code == 401


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(push, "send_push", lambda sub, payload, vapid: calls.append((sub["endpoint"], payload)))
    return calls


def setup_shared(env, ana, ben):
    tc, conn, tmp = env
    lid = make_list(ana, name="Home")
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    ana.post("/api/push/subscribe", SUB)
    ben.post("/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/ben", "keys": {"p256dh": "P", "auth": "A"}})
    return lid, tmp / "t.db"


def test_scheduler_fires_once_and_rearms(env, ana, ben, sent):
    lid, path = setup_shared(env, ana, ben)
    conn = env[1]
    iid = make_item(ana, lid, "pay bill", remind_at="2030-01-01T08:00:00Z")
    assert push.run_once(path, None, now="2029-12-31T00:00:00Z") == 0 and not sent
    assert push.run_once(path, None, now="2030-01-01T08:00:30Z") == 1
    assert sorted(e for e, _ in sent) == ["https://fcm.googleapis.com/fcm/send/abc", "https://fcm.googleapis.com/fcm/send/ben"]
    p = sent[0][1]
    assert p["title"] == "pay bill" and p["body"] == "Home" and p["item_id"] == iid and p["list_id"] == lid
    sent.clear()
    assert push.run_once(path, None, now="2030-01-01T08:01:00Z") == 0 and not sent
    # changing remind_at re-arms
    ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"remind_at": "2030-01-02T08:00:00Z"}}])
    assert item_row(conn, iid)["reminded_at"] is None
    assert push.run_once(path, None, now="2030-01-02T08:00:01Z") == 1
    assert push.run_once(path, None, now="2030-01-02T09:00:00Z") == 0
    # re-set to an earlier time also re-arms
    ana.sync([{"entity": "item", "id": iid, "ts": 4000, "fields": {"remind_at": "2030-01-01T10:00:00Z"}}])
    assert push.run_once(path, None, now="2030-01-02T09:00:00Z") == 1


def test_reminder_after_move_goes_to_new_list_members(env, ana, ben, sent):
    shared, path = setup_shared(env, ana, ben)
    mine = make_list(ana, name="Mine")
    iid = make_item(ana, mine, "call", remind_at="2030-01-01T08:00:00Z")
    ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"list_id": shared}}])
    assert push.run_once(path, None, now="2030-01-01T08:00:30Z") == 1
    assert sorted(e for e, _ in sent) == ["https://fcm.googleapis.com/fcm/send/abc", "https://fcm.googleapis.com/fcm/send/ben"]
    assert sent[0][1]["body"] == "Home"


def test_scheduler_skips_done_and_deleted(env, ana, ben, sent):
    lid, path = setup_shared(env, ana, ben)
    a = make_item(ana, lid, "done one", remind_at="2030-01-01T08:00:00Z", done=True)
    b = make_item(ana, lid, "deleted one", remind_at="2030-01-01T08:00:00Z", deleted=True)
    assert push.run_once(path, None, now="2030-01-01T09:00:00Z") == 0
    assert not sent
    # un-ticking an overdue, never-fired reminder fires it
    ana.sync([{"entity": "item", "id": a, "ts": 5000, "fields": {"done": False}}])
    assert push.run_once(path, None, now="2030-01-01T09:00:00Z") == 1


def test_scheduler_ignores_non_members(env, ana, ben, login, sent):
    tc, conn, tmp = env
    lid = make_list(ana)
    ana.post("/api/push/subscribe", SUB)
    ben.post("/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/ben", "keys": {"p256dh": "P", "auth": "A"}})
    make_item(ana, lid, "x", remind_at="2030-01-01T08:00:00Z")
    push.run_once(tmp / "t.db", None, now="2030-01-01T09:00:00Z")
    assert [e for e, _ in sent] == [SUB["endpoint"]]


def test_scheduler_drops_410_and_404_keeps_others(env, ana, ben, monkeypatch):
    lid, path = setup_shared(env, ana, ben)
    conn = env[1]

    def fake(sub, payload, vapid):
        if sub["endpoint"].endswith("abc"):
            raise WebPushException("gone", response=Resp(410))
        if sub["endpoint"].endswith("ben"):
            raise WebPushException("boom", response=Resp(500))

    monkeypatch.setattr(push, "send_push", fake)
    iid = make_item(ana, lid, "x", remind_at="2030-01-01T08:00:00Z")
    push.run_once(path, None, now="2030-01-01T09:00:00Z")
    eps = [r[0] for r in conn.execute("SELECT endpoint FROM push_subs")]
    assert eps == ["https://fcm.googleapis.com/fcm/send/ben"]  # 500 keeps the subscription
    assert item_row(conn, iid)["reminded_at"] == "2030-01-01T09:00:00Z"


def test_pick_subs_prefers_own_app_per_user():
    def s(uid, app, n):
        return {"user_id": uid, "app": app, "endpoint": n}

    subs = [s(1, "todo", "a"), s(1, "calendar", "b"), s(2, None, "c"), s(2, "todo", "d"), s(3, "chat", "e")]
    assert [x["endpoint"] for x in push.pick_subs(subs, "calendar")] == ["b", "c", "d", "e"]
    assert [x["endpoint"] for x in push.pick_subs(subs, "todo")] == ["a", "d", "e"]
    assert push.pick_subs(subs, None) == subs
