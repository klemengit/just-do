"""Sign-in attempt record for the admin app: events, daily totals, public 404 counts, log lines."""

import logging

import pytest
from fastapi.testclient import TestClient

from todo_server import app as app_mod, db, gate, signins


@pytest.fixture
def pub(tc):
    return TestClient(gate.mark_public(tc.app))


@pytest.fixture
def admin(conn, login):
    db.set_admin(conn, db.get_user_by_name(conn, "ana")["id"], True)
    return login("ana")


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    monkeypatch.setattr(app_mod.push, "notify_user", lambda *a, **k: None)


def events(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM signin_events ORDER BY id")]


def kinds(conn):
    return [e["kind"] for e in events(conn)]


def login(c, name="ben", pw="bad", **kw):
    return c.post("/api/login", json={"username": name, "password": pw, **kw})


def test_tailnet_ok_and_fail(tc, conn):
    assert login(tc, "ben", "pw-ben").status_code == 200
    assert login(tc, "ben", "nope").status_code == 401
    assert [(e["route"], e["kind"], e["username"], e["ip"]) for e in events(conn)] == [
        ("tailnet", "ok", "ben", "testclient"), ("tailnet", "fail", "ben", "testclient")]


def test_username_is_stored_as_typed_and_truncated(tc, conn):
    login(tc, "Ghost" + "x" * 100)
    login(tc, "bad\nname")
    ev = events(conn)
    assert ev[0]["username"] == "Ghost" + "x" * 59 and len(ev[0]["username"]) == 64
    assert ev[1]["username"] == "badname"


def test_locked_by_throttle_and_by_hash_slots(tc, pub, conn):
    for _ in range(5):
        login(tc, "ben")
    assert login(tc, "ben", "pw-ben").status_code == 429
    assert kinds(conn) == ["fail"] * 5 + ["locked"]
    for _ in range(app_mod.HASH_SLOTS):
        assert tc.app.state.hash_slots_public.acquire(blocking=False)
    assert login(pub, "ana", "pw-ana").status_code == 429
    assert (events(conn)[-1]["route"], events(conn)[-1]["kind"]) == ("public", "locked")


def test_public_pending_approved_rejected(pub, admin, conn):
    assert login(pub, "ben", "bad").status_code == 401
    assert login(pub, "ben", "pw-ben", device="phone").status_code == 202
    assert login(pub, "cy", "pw-cy", device="tab").status_code == 202
    by = {r["username"]: r["id"] for r in admin.get("/api/admin/pending").json()}
    assert admin.post(f"/api/admin/pending/{by['ben']}/approve").status_code == 200
    assert admin.post(f"/api/admin/pending/{by['cy']}/reject").status_code == 200
    assert [(e["kind"], e["username"]) for e in events(conn) if e["route"] == "public"] == [
        ("fail", "ben"), ("pending", "ben"), ("pending", "cy"), ("approved", "ben"), ("rejected", "cy")]


def test_pending_limit_counts_as_locked(pub, conn):
    for _ in range(app_mod.MAX_PENDING_PER_USER):
        assert login(pub, "ben", "pw-ben", device="d").status_code == 202
    assert login(pub, "ben", "pw-ben", device="d").status_code == 429
    assert kinds(conn)[-1] == "locked"


def test_no_password_or_token_is_stored(pub, tc, conn):
    wrong = "Sup3r-Wr0ng-pw"
    login(tc, "ben", wrong)
    r = login(pub, "ben", "pw-ben", device="dev-xyz")
    secret = r.json()["secret"]
    tok = login(tc, "ben", "pw-ben").json()["token"]
    pub.get("/probe")
    signins.NotFoundCounter(conn.execute("PRAGMA database_list").fetchone()[2]).flush()
    dump = " ".join(str(tuple(row)) for t in ("signin_events", "signin_daily", "public_404_daily")
                    for row in conn.execute(f"SELECT * FROM {t}"))
    for s in (wrong, "pw-ben", secret, tok):
        assert s not in dump


def test_events_are_capped_and_old_ones_dropped(conn, monkeypatch):
    monkeypatch.setattr(signins, "MAX_EVENTS", 50)
    day = 86400 * 1000
    now = db.now_ms()
    signins.record(conn, "public", "old", "1.1.1.1", "fail", now - 31 * day)
    for i in range(120):
        signins.record(conn, "public", f"u{i}", "1.1.1.1", "fail", now)
    ev = events(conn)
    assert len(ev) == 50 and ev[0]["username"] == "u70" and ev[-1]["username"] == "u119"
    # the totals are not capped by the event cap
    total = conn.execute("SELECT SUM(n) FROM signin_daily WHERE route = 'public' AND kind = 'fail'").fetchone()[0]
    assert total == 120  # the 31-day-old one is out of the 30 days kept


def test_daily_rows_older_than_30_days_are_pruned(conn):
    day = 86400 * 1000
    now = db.now_ms()
    signins.record(conn, "public", "a", None, "fail", now - 40 * day)
    signins.record(conn, "public", "a", None, "fail", now)
    assert conn.execute("SELECT COUNT(*) FROM signin_daily").fetchone()[0] == 1


def test_404_counted_on_public_only(tc, pub, admin):
    for p in ("/wp-login.php", "/wp-login.php", "/probe.txt", "/api/nothing/there", "/todo/nope.js"):
        assert pub.get(p).status_code == 404
    assert tc.get("/wp-login.php").status_code == 404  # tailnet: not counted
    assert tc.get("/api/nothing").status_code == 404
    day = admin.get("/api/admin/signins").json()["days"][0]
    assert day["not_found"] == 5
    assert day["top_paths"][0] == {"path": "/wp-login.php", "n": 2}
    assert {p["path"] for p in day["top_paths"]} == {"/wp-login.php", "/probe.txt", "/api/nothing/there", "/todo/nope.js"}


def test_app_level_api_answers_on_public_are_not_probes(pub, admin):
    pub.get("/api/me")  # 401 without a token
    p = login(pub, "ben", "pw-ben", device="d").json()
    pid = admin.get("/api/admin/pending").json()[0]["id"]
    admin.post(f"/api/admin/pending/{pid}/approve")
    tok = pub.post("/api/login/pending", json={"pending_id": p["pending_id"], "secret": p["secret"]}).json()["token"]
    r = pub.delete("/api/me/devices/nope", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 404  # the app's own 404
    assert admin.get("/api/admin/signins").json()["days"][0]["not_found"] == 0


def test_404_paths_are_truncated_top_10_and_bounded(pub, admin, monkeypatch):
    pub.get("/" + "a" * 300)
    for i in range(15):
        pub.get(f"/p{i}")
    admin.get("/api/admin/signins")  # flushes the first batch
    monkeypatch.setattr(signins, "MAX_PATHS_PER_DAY", 5)
    for i in range(10):
        pub.get(f"/q{i}")
    j = admin.get("/api/admin/signins").json()
    d = j["days"][0]
    assert len(d["top_paths"]) == 10
    assert all(len(p["path"]) <= 100 for p in d["top_paths"])
    assert d["not_found"] == 26


def test_404_rows_stay_bounded(conn, monkeypatch):
    monkeypatch.setattr(signins, "MAX_PATHS_PER_DAY", 5)
    counter = signins.NotFoundCounter(conn.execute("PRAGMA database_list").fetchone()[2])
    for i in range(30):
        counter.add(f"/x{i}")
        if i % 7 == 0:
            counter.flush()
    counter.flush()
    rows = conn.execute("SELECT path, n FROM public_404_daily").fetchall()
    assert len(rows) <= 5 + 2  # five paths, (other), total
    assert {r[0]: r[1] for r in rows}[""] == 30


def test_endpoint_shape_and_order(tc, pub, admin):
    login(pub, "ben", "bad")
    login(tc, "ben", "bad")
    pub.get("/x")
    j = admin.get("/api/admin/signins").json()
    assert set(j) == {"events", "days"} and len(j["days"]) == 30
    assert [e["kind"] for e in j["events"]][:2] == ["fail", "fail"]
    assert j["events"][0]["route"] == "tailnet" and j["events"][1]["route"] == "public"
    assert set(j["events"][0]) == {"id", "at", "route", "username", "ip", "kind"}
    d = j["days"][0]
    assert d["public"]["fail"] == 1 and d["tailnet"]["fail"] == 1 and d["tailnet"]["ok"] == 1


def test_endpoint_limit_200(admin, conn):
    for i in range(230):
        signins.record(conn, "public", f"u{i}", None, "fail")
    assert len(admin.get("/api/admin/signins").json()["events"]) == 200


def test_endpoint_admin_only_and_closed_on_public(tc, pub, admin, login):
    assert tc.get("/api/admin/signins").status_code == 401
    assert login("ben").get("/api/admin/signins").status_code == 403
    assert admin.get("/api/admin/signins").status_code == 200
    assert pub.get("/api/admin/signins", headers=admin.h).status_code == 404


def test_log_lines(tc, pub, caplog):
    with caplog.at_level("INFO", logger="todo.public"):
        pub.get("/wp-login.php?q=hidden")
        login(pub, "ben", "bad")
        login(tc, "ben", "bad")
        pub.get("/api/me")  # 401
        pub.post("/api/login", content="x" * (gate.PUBLIC_MAX_BODY + 5))  # 413
    text = caplog.text
    assert "public 404 GET /wp-login.php from testclient" in text and "hidden" not in text
    assert "public 401 GET /api/me" in text and "public 413 POST /api/login" in text
    fails = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(fails) == 2
    assert "route=public" in fails[0].getMessage() and "route=tailnet" in fails[1].getMessage()
    assert "user='ben'" in fails[0].getMessage() and "ip=testclient" in fails[0].getMessage()
    caplog.clear()
    with caplog.at_level("INFO", logger="todo.public"):
        tc.get("/wp-login.php")  # tailnet request: no public line
    assert "public 404" not in caplog.text


def test_migration_creates_tables(tmp_path):
    p = tmp_path / "x.db"
    db.init_db(p)
    db.init_db(p)
    c = db.connect(p)
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"signin_events", "signin_daily", "public_404_daily"} <= names
