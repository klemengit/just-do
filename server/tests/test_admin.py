import sqlite3

import pytest

from fastapi.testclient import TestClient

from todo_server import admin, db
from todo_server.app import create_app


def make_admin(conn, name="ana"):
    db.set_admin(conn, db.get_user_by_name(conn, name)["id"], True)


def test_non_admin_gets_403(tc, conn, ben):
    assert ben.get("/api/admin/users").status_code == 403
    assert ben.post("/api/admin/users", {"username": "x", "password": "p"}).status_code == 403
    assert ben.post("/api/admin/users/1/password", {"password": "p"}).status_code == 403
    assert ben.patch("/api/admin/users/1", {"display_name": "Z"}).status_code == 403
    assert ben.post("/api/admin/users/1/revoke-tokens").status_code == 403
    assert ben.post("/api/admin/users/1/admin", {"is_admin": True}).status_code == 403


def test_unauthenticated_401(tc):
    assert tc.get("/api/admin/users").status_code == 401


def test_me_and_login_expose_is_admin(tc, conn, login):
    make_admin(conn)
    assert login("ana").user["is_admin"] is True
    assert login("ben").get("/api/me").json()["is_admin"] is False


def test_list_users(tc, conn, login):
    make_admin(conn)
    ana = login("ana")
    login("ben")
    rows = ana.get("/api/admin/users").json()
    assert [r["username"] for r in rows] == ["ana", "ben", "cy"]
    by = {r["username"]: r for r in rows}
    assert by["ana"]["is_admin"] and not by["ben"]["is_admin"]
    assert by["ben"]["lists"] == 1 and by["ben"]["tokens"] == 1
    assert by["ben"]["last_seen"] is not None
    assert by["cy"]["tokens"] == 0 and by["cy"]["last_seen"] is None


def test_create_user_can_log_in(tc, conn, login):
    make_admin(conn)
    ana = login("ana")
    r = ana.post("/api/admin/users", {"username": "dan", "display_name": "Dan", "password": "pw-dan"})
    assert r.status_code == 201
    assert r.json()["lists"] == 1 and r.json()["display_name"] == "Dan"
    assert login("dan").user["display_name"] == "Dan"
    assert ana.post("/api/admin/users", {"username": "DAN", "password": "x"}).status_code == 409
    assert ana.post("/api/admin/users", {"username": " ", "password": "x"}).status_code == 422


def test_set_password(tc, conn, login):
    make_admin(conn)
    ana = login("ana")
    uid = db.get_user_by_name(conn, "ben")["id"]
    assert ana.post(f"/api/admin/users/{uid}/password", {"password": "new"}).status_code == 200
    r = tc.post("/api/login", json={"username": "ben", "password": "pw-ben"})
    assert r.status_code == 401
    r = tc.post("/api/login", json={"username": "ben", "password": "new"})
    assert r.status_code == 200
    assert ana.post(f"/api/admin/users/{uid}/password", {"password": ""}).status_code == 422
    assert ana.post("/api/admin/users/999/password", {"password": "x"}).status_code == 404


def test_rename(tc, conn, login):
    make_admin(conn)
    ana = login("ana")
    uid = db.get_user_by_name(conn, "ben")["id"]
    r = ana.patch(f"/api/admin/users/{uid}", {"display_name": "Benny"})
    assert r.json()["display_name"] == "Benny"
    assert ana.patch(f"/api/admin/users/{uid}", {"display_name": " "}).status_code == 422


def test_revoke_tokens(tc, conn, login):
    make_admin(conn)
    ana, ben = login("ana"), login("ben")
    uid = ben.user["id"]
    assert ana.post(f"/api/admin/users/{uid}/revoke-tokens").json() == {"revoked": 1}
    assert ben.get("/api/me").status_code == 401
    assert ana.get("/api/me").status_code == 200


def test_set_admin_and_last_admin(tc, conn, login):
    make_admin(conn)
    ana = login("ana")
    ben_id = db.get_user_by_name(conn, "ben")["id"]
    r = ana.post(f"/api/admin/users/{ben_id}/admin", {"is_admin": True})
    assert r.json()["is_admin"] is True
    assert login("ben").get("/api/admin/users").status_code == 200
    # Two admins: ana may demote herself, ben is then the last one.
    assert ana.post(f"/api/admin/users/{ana.user['id']}/admin", {"is_admin": False}).status_code == 200
    ben = login("ben")
    r = ben.post(f"/api/admin/users/{ben_id}/admin", {"is_admin": False})
    assert r.status_code == 400
    assert ben.get("/api/admin/users").status_code == 200


def test_migration_makes_lowest_id_admin(tmp_path):
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.executescript(
        """CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
           display_name TEXT NOT NULL, pw_hash TEXT NOT NULL);
           INSERT INTO users (username, display_name, pw_hash) VALUES ('a','a','x'),('b','b','x');"""
    )
    c.commit()
    c.close()
    db.init_db(path)
    db.init_db(path)  # second run must not change anything
    conn = db.connect(path)
    assert [r["is_admin"] for r in conn.execute("SELECT * FROM users ORDER BY id")] == [1, 0]


def test_cli_set_admin(env, monkeypatch):
    _, conn, tmp_path = env
    monkeypatch.setenv("TODO_DB", str(tmp_path / "t.db"))
    make_admin(conn)
    admin.main(["set-admin", "ben"])
    assert db.get_user_by_name(conn, "ben")["is_admin"] == 1
    admin.main(["set-admin", "ben", "--off"])
    assert db.get_user_by_name(conn, "ben")["is_admin"] == 0
    with pytest.raises(SystemExit, match="last admin"):
        admin.main(["set-admin", "ana", "--off"])


def test_list_and_delete_one_token(tc, conn, login):
    make_admin(conn)
    ana = login("ana")
    ben1, ben2 = login("ben"), login("ben")
    ben_id = ben1.user["id"]
    rows = ana.get(f"/api/admin/users/{ben_id}/tokens").json()
    assert len(rows) == 2
    assert all(len(r["id"]) == 12 and r["device"] == "t" and not r["current"] for r in rows)
    assert rows[0]["last_used_at"] is None
    own = ana.get(f"/api/admin/users/{ana.user['id']}/tokens").json()
    assert [r["current"] for r in own] == [True]
    tid = rows[0]["id"]
    assert ana.delete(f"/api/admin/users/{ben_id}/tokens/{tid}").status_code == 200
    assert len(ana.get(f"/api/admin/users/{ben_id}/tokens").json()) == 1
    assert ana.delete(f"/api/admin/users/{ben_id}/tokens/{tid}").status_code == 404
    assert ana.get("/api/admin/users/999/tokens").status_code == 404
    assert sorted([ben1.get("/api/me").status_code, ben2.get("/api/me").status_code]) == [200, 401]


def test_token_endpoints_admin_only(tc, conn, ben):
    assert ben.get("/api/admin/users/1/tokens").status_code == 403
    assert ben.delete("/api/admin/users/1/tokens/abc").status_code == 403
    assert tc.get("/api/admin/users/1/tokens").status_code == 401


def test_last_used_is_throttled(tc, conn, login):
    ben = login("ben")
    q = "SELECT last_used_at FROM tokens WHERE user_id = ?"
    assert conn.execute(q, (ben.user["id"],)).fetchone()[0] is None
    ben.get("/api/me")
    first = conn.execute(q, (ben.user["id"],)).fetchone()[0]
    assert first is not None
    ben.get("/api/me")
    assert conn.execute(q, (ben.user["id"],)).fetchone()[0] == first
    old = first - db.LAST_USED_THROTTLE_MS - 1000
    conn.execute("UPDATE tokens SET last_used_at = ?", (old,))
    ben.get("/api/me")
    assert conn.execute(q, (ben.user["id"],)).fetchone()[0] > old


# --- purge-chat: the chat that older versions kept in todo.db --------------------------

OLD_CHAT = """
CREATE TABLE agent_machines (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL, last_seen INTEGER);
CREATE TABLE chat_threads (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '', machine_id TEXT REFERENCES agent_machines(id));
CREATE TABLE chat_messages (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
    text TEXT NOT NULL);
CREATE TABLE agent_heartbeat (user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, last_seen INTEGER NOT NULL);
"""


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    """A todo.db of an older version: chat tables with data, agent tokens, chat settings and photo folders."""
    path = tmp_path / "srv" / "todo.db"
    monkeypatch.setenv("TODO_DB", str(path))
    db.init_db(path)
    conn = db.connect(path)
    db.add_user(conn, "ana", "pw")
    conn.executescript(OLD_CHAT)
    conn.executescript(
        """INSERT INTO agent_machines VALUES ('m1', 1, 'laptop', 1);
        INSERT INTO chat_threads VALUES ('t1', 1, 'hello', 'm1'), ('t2', 1, 'again', NULL);
        INSERT INTO chat_messages VALUES ('x1', 't1', 'secret words'), ('x2', 't2', 'more');
        INSERT INTO agent_heartbeat VALUES (1, 1);
        INSERT INTO settings VALUES ('chat_page_secret', 's'), ('chat_notify_sessions:1', '1'), ('other', 'keep');"""
    )
    conn.execute("ALTER TABLE tokens ADD COLUMN machine_id TEXT")
    conn.execute("INSERT INTO tokens (token_hash, user_id, device, created_at, kind, machine_id) VALUES ('a', 1, 'laptop', 1, 'agent', 'm1')")
    conn.execute("INSERT INTO tokens (token_hash, user_id, device, created_at) VALUES ('u', 1, 'phone', 1)")
    (path.parent / "chat-photos" / "t1").mkdir(parents=True)
    (path.parent / "chat-photos" / "t1" / "p.jpg").write_bytes(b"x")
    conn.close()
    return path


def counts(path):
    conn = db.connect(path)
    try:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("chat_threads", "chat_messages", "agent_machines", "agent_heartbeat", "tokens", "users")}
    finally:
        conn.close()


def test_old_database_opens_unchanged(old_db, tmp_path):
    before = counts(old_db)
    TestClient(create_app(old_db, tmp_path / "web"))  # opens and migrates
    assert counts(old_db) == before
    conn = db.connect(old_db)
    assert conn.execute("SELECT kind FROM tokens WHERE token_hash = 'a'").fetchone()[0] == "agent"
    assert db.user_for_token(conn, "a") is None  # an agent token never signs in


def test_new_database_has_no_chat_tables(tmp_path):
    path = tmp_path / "new.db"
    db.init_db(path)
    names = {r[0] for r in db.connect(path).execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not {n for n in names if n.startswith("chat_") or n.startswith("agent_")}


def test_purge_chat(old_db, capsys):
    conn = db.connect(old_db)
    conn.execute("UPDATE agent_machines SET last_seen = ?", (db.now_ms(),))
    conn.close()
    with pytest.raises(SystemExit, match="24 hours"):  # a machine was here a moment ago
        admin.main(["purge-chat", "--yes"])
    conn = db.connect(old_db)
    conn.execute("UPDATE agent_machines SET last_seen = 1")
    conn.close()
    before = counts(old_db)
    admin.main(["purge-chat"])
    out = capsys.readouterr().out
    assert "Dry run" in out and "2 threads" in out and "1 agent tokens" in out and "threads of ana: 2" in out
    assert counts(old_db) == before and (old_db.parent / "chat-photos").is_dir()
    admin.main(["purge-chat", "--yes"])
    assert "Deleted" in capsys.readouterr().out
    after = counts(old_db)
    assert after == {"chat_threads": 0, "chat_messages": 0, "agent_machines": 0, "agent_heartbeat": 0, "tokens": 1, "users": 1}
    conn = db.connect(old_db)
    assert conn.execute("SELECT key FROM settings").fetchall()[0][0] == "other"
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 1
    assert not (old_db.parent / "chat-photos").exists()
    conn.close()
    assert b"secret words" not in old_db.read_bytes()


def test_purge_chat_on_a_new_database(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TODO_DB", str(tmp_path / "new.db"))
    admin.main(["purge-chat", "--yes"])
    assert "Deleted" in capsys.readouterr().out
