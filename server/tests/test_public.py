"""The public listener: allowlist, device approval, devices, login limits, headers."""

import re

import pytest
from fastapi.testclient import TestClient

from todo_server import db, gate, push

from conftest import Client

# Every route that the public listener serves. Anything else must answer 404 there.
# A new route is closed on the public listener until it is added here AND in gate.PUBLIC_API.
PUBLIC_ROUTES = {
    ("POST", "/api/login"),
    ("POST", "/api/login/pending"),
    ("POST", "/api/logout"),
    ("GET", "/api/me"),
    ("PATCH", "/api/me"),
    ("POST", "/api/me/tasks"),
    ("GET", "/api/me/devices"),
    ("DELETE", "/api/me/devices/{device_id}"),
    ("GET", "/api/users"),
    ("GET", "/api/stores"),
    ("GET", "/api/store-set"),
    ("PUT", "/api/store-set"),
    ("GET", "/api/push/key"),
    ("POST", "/api/push/subscribe"),
    ("DELETE", "/api/push/subscribe"),
    ("GET", "/api/events"),
    ("POST", "/api/sync"),
    ("POST", "/api/lists/{list_id}/members"),
    ("DELETE", "/api/lists/{list_id}/members/{user_id}"),
    ("POST", "/api/client-log"),
    ("GET", "/reset"),
    ("POST", "/api/cal/sync"),
    ("POST", "/api/cal/calendars/{cal_id}/members"),
    ("DELETE", "/api/cal/calendars/{cal_id}/members/{user_id}"),
    ("GET", "/api/cal/config"),
    ("GET", "/api/cal/reminders"),
    ("PUT", "/api/cal/reminders"),
    ("POST", "/api/cal/reminders/snooze"),
    ("POST", "/api/cal/reminders/test"),
    ("GET", "/api/cal/sources"),
    ("PUT", "/api/cal/sources/{source_id}/calendars"),
    ("POST", "/api/cal/sources/{source_id}/refresh"),
}


@pytest.fixture
def pub(tc):
    """A client of the public listener (same app, requests marked public)."""
    return TestClient(gate.mark_public(tc.app))


@pytest.fixture
def admin(conn, login):
    db.set_admin(conn, db.get_user_by_name(conn, "ana")["id"], True)
    return login("ana")


def walk_routes(routes, prefix=""):
    """(path, methods) of every route, also those of included routers."""
    for route in routes:
        if hasattr(route, "original_router"):
            yield from walk_routes(route.original_router.routes, prefix + route.include_context.prefix)
        elif getattr(route, "path", None) is not None and hasattr(route, "methods"):
            yield prefix + route.path, route.methods or ()
        else:
            pytest.fail(f"mount or route of an unknown kind: {route!r}; add a rule for it")


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(push, "notify_user", lambda db_path, vapid, uid, payload, app=None: sent.append((uid, payload, app)))
    return sent


def public_login(pub, name="ben", password=None, device=""):
    return pub.post("/api/login", json={"username": name, "password": password or "pw-" + name, "device": device})


def poll(pub, started, **over):
    """Poll a pending sign-in; `started` is the JSON of the 202 answer."""
    body = {"pending_id": started["pending_id"], "secret": started["secret"], **over}
    return pub.post("/api/login/pending", json=body)


def approve_all(admin):
    for p in admin.get("/api/admin/pending").json():
        assert admin.post(f"/api/admin/pending/{p['id']}/approve").status_code == 200


def public_token(pub, admin, name="ben", device="phone"):
    r = public_login(pub, name, device=device)
    assert r.status_code == 202, r.text
    approve_all(admin)
    r = poll(pub, r.json())
    assert r.json()["status"] == "approved", r.text
    return r.json()["token"]


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


# --- the allowlist ------------------------------------------------------------


def _sample(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def test_every_route_matches_the_allowlist(tc, pub):
    seen = set()
    for path, methods in walk_routes(tc.app.routes):
        for method in sorted(methods):
            if method in ("HEAD", "OPTIONS"):
                continue
            if path == "/{path:path}":  # the static files, checked separately below
                continue
            seen.add((method, path))
            url = _sample(path)
            got = pub.request(method, url).status_code
            if (method, path) in PUBLIC_ROUTES:
                assert got != 404, (method, path, got)
            else:
                assert got == 404, (method, path, got)
    assert PUBLIC_ROUTES <= seen, PUBLIC_ROUTES - seen  # the list above has no stale entries


def test_blocked_paths_answer_404_even_with_a_valid_public_token(tc, pub, admin, pushes):
    t = public_token(pub, admin)
    for method, url in [
        ("GET", "/api/admin/users"),
        ("GET", "/api/admin/devices"),
        ("GET", "/api/admin/pending"),
        ("POST", "/api/cal/sources"),
        ("DELETE", "/api/cal/sources/x"),
        ("GET", "/api/cal/oauth/google/start"),
        ("GET", "/api/cal/oauth/google/callback"),
        ("GET", "/chat/"),
        ("GET", "/admin/"),
        ("GET", "/api/nothing"),
        ("GET", "/api"),
    ]:
        assert pub.request(method, url, headers=bearer(t)).status_code == 404, (method, url)
    assert pub.get("/api/me", headers=bearer(t)).status_code == 200


def test_static_allowlist(env):
    tc, _, tmp = env
    web = tmp / "web"
    for d in ("todo", "calendar", "admin"):
        (web / d).mkdir(parents=True)
        (web / d / "index.html").write_text(f"<p>{d}</p>")
        (web / d / "app.js").write_text("//")
    (web / "secret.txt").write_text("x")
    pub = TestClient(gate.mark_public(tc.app))
    for url in ("/todo/", "/todo/app.js", "/calendar/", "/calendar/app.js", "/calendar/deep/link", "/todo", "/", "/reset"):
        assert pub.get(url, follow_redirects=False).status_code in (200, 307), url
    for url in ("/chat/", "/chat/app.js", "/admin/", "/admin/app.js", "/secret.txt", "/todo/../chat/app.js",
                "/todo/%2e%2e/chat/app.js", "/todo/..%5cchat/app.js", "/tests/e2e.py", "/sw.js"):
        assert pub.get(url, follow_redirects=False).status_code == 404, url
    # the tailnet listener still serves them
    assert tc.get("/chat/app.js").status_code == 404  # the chat is not served here
    assert tc.get("/admin/app.js").status_code == 200
    assert tc.get("/admin/").status_code == 200 and tc.get("/admin/").text == "<p>admin</p>"
    assert tc.get("/admin", follow_redirects=False).status_code == 307
    for url in ("/admin", "/admin/", "/admin/index.html", "/admin/admin.css"):
        assert pub.get(url, follow_redirects=False).status_code == 404, url


def test_public_flag_is_not_a_header(tc):
    r = tc.get("/api/admin/users", headers={"X-Forwarded-Port": "8001", "Host": "x:8001", "todo_public": "1"})
    assert r.status_code == 401  # still the tailnet listener: reaches the route


def test_body_limit_on_public_only(tc, pub):
    big = "x" * (gate.PUBLIC_MAX_BODY + 10)
    assert pub.post("/api/login", content=big).status_code == 413
    assert tc.post("/api/sync", content=big).status_code != 413  # private: only the 8 MB cap, not 1 MB


# --- device approval -----------------------------------------------------------


def test_public_login_needs_approval(tc, pub, admin, pushes):
    r = public_login(pub, "ben", device="cal-android")
    assert r.status_code == 202
    assert set(r.json()) == {"pending_id", "secret", "expires_at", "code"}
    pid = r.json()
    assert "token" not in r.text
    # admin was notified, once, on the todo app
    assert len(pushes) == 1 and pushes[0][0] == admin.user["id"] and pushes[0][2] == "todo"
    assert "New device wants to sign in: ben" in pushes[0][1]["body"] and "cal-android" in pushes[0][1]["body"]
    # pending until approved
    assert poll(pub, pid).json()["status"] == "pending"
    rows = admin.get("/api/admin/pending").json()
    assert len(rows) == 1
    p = rows[0]
    assert p["username"] == "ben" and p["label"] == "cal-android" and p["ip"] == "testclient"
    assert p["expires_at"] - p["created_at"] == db.PENDING_MS
    assert admin.post(f"/api/admin/pending/{p['id']}/approve").status_code == 200
    r = poll(pub, pid)
    assert r.status_code == 200 and r.json()["status"] == "approved"
    out = r.json()
    assert out["user"]["username"] == "ben" and out["token"]
    # same shape as a normal login
    normal = tc.post("/api/login", json={"username": "ben", "password": "pw-ben", "device": "t"}).json()
    assert set(out) - {"status"} == set(normal)
    # the token works on the public listener, once handed out
    assert pub.get("/api/me", headers=bearer(out["token"])).json()["username"] == "ben"
    assert poll(pub, pid).json()["status"] == "expired"  # not handed out twice
    assert admin.get("/api/admin/pending").json() == []


def test_label_from_user_agent(pub, admin, pushes):
    ua = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/126.0 Mobile Safari/537.36"
    pub.post("/api/login", json={"username": "ben", "password": "pw-ben"}, headers={"User-Agent": ua})
    assert admin.get("/api/admin/pending").json()[0]["label"] == "Android Chrome"


def test_wrong_password_on_public_makes_nothing(pub, admin, pushes):
    assert public_login(pub, "ben", "nope").status_code == 401
    assert public_login(pub, "ghost", "nope").status_code == 401
    assert admin.get("/api/admin/pending").json() == []
    assert pushes == []


def test_reject(pub, admin, pushes):
    pid = public_login(pub).json()
    p = admin.get("/api/admin/pending").json()[0]
    assert admin.post(f"/api/admin/pending/{p['id']}/reject").status_code == 200
    assert poll(pub, pid).json() == {"status": "rejected"}
    assert poll(pub, pid).json() == {"status": "rejected"}
    assert admin.post(f"/api/admin/pending/{p['id']}/approve").status_code == 404  # decided already


def test_expiry(pub, admin, conn, pushes):
    pid = public_login(pub).json()
    conn.execute("UPDATE pending_devices SET expires_at = ?", (db.now_ms() - 1,))
    assert poll(pub, pid).json() == {"status": "expired"}
    assert admin.get("/api/admin/pending").json() == []
    pid = public_login(pub).json()
    p = admin.get("/api/admin/pending").json()[0]
    conn.execute("UPDATE pending_devices SET expires_at = ?", (db.now_ms() - 1,))
    assert admin.post(f"/api/admin/pending/{p['id']}/approve").status_code == 404
    assert pub.post("/api/login/pending", json={"pending_id": "x", "secret": "unknown"}).json() == {"status": "expired"}


def test_approval_endpoints_are_admin_only_and_tailnet_only(tc, pub, admin, login, pushes):
    public_login(pub)
    p = admin.get("/api/admin/pending").json()[0]
    ben = login("ben")
    assert ben.get("/api/admin/pending").status_code == 403
    assert ben.post(f"/api/admin/pending/{p['id']}/approve").status_code == 403
    assert tc.get("/api/admin/pending").status_code == 401
    assert pub.post(f"/api/admin/pending/{p['id']}/approve", headers=admin.h).status_code == 404


def test_pending_limit_per_user(pub, pushes):
    codes = [public_login(pub).status_code for _ in range(7)]
    assert codes == [202] * 5 + [429] * 2


def test_poll_is_rate_limited(pub):
    codes = [pub.post("/api/login/pending", json={"pending_id": "x", "secret": "x"}).status_code for _ in range(62)]
    assert codes[:60] == [200] * 60 and codes[60:] == [429, 429]


def test_poll_secret_is_not_in_the_url(pub, admin, pushes):
    started = public_login(pub).json()
    assert pub.get(f"/api/login/pending/{started['secret']}").status_code == 404  # no URL form any more
    assert pub.get(f"/api/login/pending/{started['pending_id']}").status_code == 404
    # id and secret must belong together
    other = public_login(pub).json()
    assert poll(pub, started, pending_id=other["pending_id"]).json() == {"status": "expired"}
    approve_all(admin)
    assert poll(pub, started, pending_id=other["pending_id"]).json() == {"status": "expired"}
    assert poll(pub, started).json()["status"] == "approved"
    assert pub.post("/api/login/pending", json={"pending_id": "x"}).status_code == 422


def test_tailnet_login_unchanged(tc):
    r = tc.post("/api/login", json={"username": "ben", "password": "pw-ben", "device": "t"})
    assert r.status_code == 200 and r.json()["token"]


# --- devices -------------------------------------------------------------------


def test_tokens_are_bound_to_their_route(tc, pub, admin, login, pushes):
    tail = login("ben").token
    public = public_token(pub, admin)
    assert tc.get("/api/me", headers=bearer(tail)).status_code == 200
    assert tc.get("/api/me", headers=bearer(public)).status_code == 200  # a public token also works on the tailnet
    assert pub.get("/api/me", headers=bearer(tail)).status_code == 401  # a tailnet token does not work from outside
    assert pub.get("/api/events", headers=bearer(tail)).status_code == 401


def test_agent_token_unchanged_on_public(tc, pub, conn):
    conn.execute("INSERT INTO tokens (token_hash, user_id, device, created_at, kind) VALUES (?,?,?,?,'agent')",
                 (db.token_hash("old-agent"), 1, "laptop", 1))
    assert pub.get("/api/me", headers=bearer("old-agent")).status_code == 401
    assert tc.get("/api/me", headers=bearer("old-agent")).status_code == 401


def test_my_devices_list_and_revoke(tc, pub, admin, login, pushes):
    tail = login("ben")
    t = public_token(pub, admin, device="phone")
    r = pub.get("/api/me/devices", headers=bearer(t))
    assert r.status_code == 200
    devs = r.json()
    assert {d["route"] for d in devs} == {"tailnet", "public"}
    cur = next(d for d in devs if d["current"])
    assert cur["route"] == "public" and cur["label"] == "phone" and cur["last_ip"] == "testclient"
    assert cur["last_used_at"] is not None
    assert all(set(d) >= {"id", "label", "route", "created_at", "last_used_at", "last_ip", "current"} for d in devs)
    other = next(d for d in devs if not d["current"])
    assert "token" not in r.text
    assert admin.get("/api/me/devices").json() and all(d["id"] != other["id"] for d in admin.get("/api/me/devices").json())
    # from the internet a token cannot end a tailnet device, and does not see its address
    assert other["route"] == "tailnet" and other["last_ip"] is None
    assert pub.delete(f"/api/me/devices/{other['id']}", headers=bearer(t)).status_code == 404
    assert tail.get("/api/me").status_code == 200
    # on the tailnet it can
    assert tail.delete(f"/api/me/devices/{other['id']}").status_code == 200
    assert tail.get("/api/me").status_code == 401
    assert pub.delete(f"/api/me/devices/{other['id']}", headers=bearer(t)).status_code == 404
    # not another user's device
    adev = admin.get("/api/me/devices").json()[0]
    assert pub.delete(f"/api/me/devices/{adev['id']}", headers=bearer(t)).status_code == 404
    assert admin.get("/api/me").status_code == 200
    # revoke the current one
    assert pub.delete(f"/api/me/devices/{cur['id']}", headers=bearer(t)).status_code == 200
    assert pub.get("/api/me", headers=bearer(t)).status_code == 401


def test_agent_tokens_are_not_devices(tc, conn, admin):
    conn.execute("INSERT INTO tokens (token_hash, user_id, device, created_at, kind) VALUES (?,?,?,?,'agent')",
                 (db.token_hash("old-agent"), admin.user["id"], "laptop", 1))
    assert all(d["label"] != "laptop" for d in admin.get("/api/me/devices").json())
    assert all(d["label"] != "laptop" for d in admin.get("/api/admin/devices").json())


def test_admin_devices(tc, pub, admin, login, pushes):
    login("cy")
    t = public_token(pub, admin)
    rows = admin.get("/api/admin/devices").json()
    assert {r["username"] for r in rows} == {"ana", "cy", "ben"}
    ben_dev = next(r for r in rows if r["username"] == "ben")
    assert ben_dev["route"] == "public" and ben_dev["label"] == "phone"
    assert login("ben").get("/api/admin/devices").status_code == 403
    assert pub.get("/api/admin/devices", headers=bearer(t)).status_code == 404
    assert admin.delete(f"/api/admin/devices/{ben_dev['id']}").status_code == 200
    assert pub.get("/api/me", headers=bearer(t)).status_code == 401
    assert admin.delete(f"/api/admin/devices/{ben_dev['id']}").status_code == 404


def test_last_used_and_ip_update_at_most_once_a_minute(tc, conn, login):
    ben = login("ben")
    q = "SELECT last_used_at, last_ip FROM tokens WHERE user_id = ?"
    ben.get("/api/me")
    first = conn.execute(q, (ben.user["id"],)).fetchone()
    assert first[0] and first[1] == "testclient"
    ben.get("/api/me")
    assert conn.execute(q, (ben.user["id"],)).fetchone()[0] == first[0]
    conn.execute("UPDATE tokens SET last_used_at = ?", (first[0] - db.LAST_USED_THROTTLE_MS - 1000,))
    ben.get("/api/me")
    assert conn.execute(q, (ben.user["id"],)).fetchone()[0] >= first[0]


def test_public_token_expires_after_90_days_unused(pub, admin, conn, pushes):
    t = public_token(pub, admin)
    day = 24 * 3600 * 1000
    conn.execute("UPDATE tokens SET last_used_at = ? WHERE route = 'public'", (db.now_ms() - 89 * day,))
    assert pub.get("/api/me", headers=bearer(t)).status_code == 200  # use renews it
    conn.execute("UPDATE tokens SET last_used_at = ? WHERE route = 'public'", (db.now_ms() - 91 * day,))
    assert pub.get("/api/me", headers=bearer(t)).status_code == 401
    assert conn.execute("SELECT COUNT(*) FROM tokens WHERE route = 'public'").fetchone()[0] == 0


def test_tailnet_tokens_do_not_expire_by_idle_time(tc, conn, login):
    ben = login("ben")
    conn.execute("UPDATE tokens SET last_used_at = ?, created_at = ?", (1000, 1000))
    assert ben.get("/api/me").status_code == 200


def test_migration_adds_columns(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE tokens (token_hash TEXT PRIMARY KEY, user_id INTEGER, device TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL);"
                    "INSERT INTO tokens VALUES ('h', 1, 'old', 5);")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    row = c.execute("SELECT route, last_ip, kind FROM tokens").fetchone()
    assert tuple(row) == ("tailnet", None, "user")


# --- login limits --------------------------------------------------------------


def fail(c, name="ben", n=1, pw="bad"):
    return [c.post("/api/login", json={"username": name, "password": pw}).status_code for _ in range(n)]


def test_user_lockout_then_growing_delay(tc):
    clock = [1000.0]
    tc.app.state.throttle.clock = lambda: clock[0]
    assert fail(tc, n=5) == [401] * 5
    r = tc.post("/api/login", json={"username": "ben", "password": "pw-ben"})  # right password, but locked
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    first = int(r.headers["retry-after"])
    assert tc.post("/api/login", json={"username": "ANA", "password": "pw-ana"}).status_code == 200  # others unaffected
    clock[0] += first + 1
    # fail again without a successful login in between: the next lock is longer
    clock[0] += 1
    assert fail(tc, n=5) == [401] * 5
    second = int(tc.post("/api/login", json={"username": "ben", "password": "x"}).headers["retry-after"])
    assert second > first


def test_lockout_applies_to_unknown_users_and_names_case_insensitive(tc):
    assert fail(tc, "ghost", 5) == [401] * 5
    assert fail(tc, "GHOST", 1) == [429]


def test_ip_lockout(tc):
    codes = [tc.post("/api/login", json={"username": f"u{i}", "password": "bad"}).status_code for i in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]
    assert tc.post("/api/login", json={"username": "ana", "password": "pw-ana"}).status_code == 429


def test_lockout_also_on_public(pub, pushes):
    assert fail(pub, n=5) == [401] * 5
    assert public_login(pub).status_code == 429


def test_public_failures_do_not_lock_the_tailnet(tc, pub, pushes):
    assert fail(pub, n=5) == [401] * 5
    assert public_login(pub).status_code == 429  # locked on the public listener
    r = tc.post("/api/login", json={"username": "ben", "password": "pw-ben"})
    assert r.status_code == 200 and r.json()["token"]
    # many public failures from one address do not lock the address on the tailnet either
    for i in range(12):
        pub.post("/api/login", json={"username": f"u{i}", "password": "bad"})
    assert tc.post("/api/login", json={"username": "ana", "password": "pw-ana"}).status_code == 200


def test_success_resets_the_count(tc):
    assert fail(tc, n=4) == [401] * 4
    assert tc.post("/api/login", json={"username": "ben", "password": "pw-ben"}).status_code == 200
    assert fail(tc, n=4) == [401] * 4


def test_failures_are_logged_with_coarse_ip(tc, caplog):
    with caplog.at_level("WARNING", logger="todo.public"):
        fail(tc, "ben", 1)
    assert "sign-in failed" in caplog.text and "route=tailnet" in caplog.text and "user='ben'" in caplog.text and "ip=testclient" in caplog.text
    assert gate.coarse_ip("203.0.113.77") == "203.0.113.0/24"
    assert gate.coarse_ip("2001:db8:1:2:3:4:5:6") == "2001:db8:1::/48"


# --- headers -------------------------------------------------------------------


def test_headers_on_both_listeners(env):
    tc, _, tmp = env
    (tmp / "web" / "todo").mkdir(parents=True)
    (tmp / "web" / "todo" / "index.html").write_text("<p>hi</p>")
    pub = TestClient(gate.mark_public(tc.app))
    for client, hsts in ((tc, False), (pub, True)):
        for url in ("/todo/", "/api/me", "/api/nothing"):
            r = client.get(url)
            assert r.headers["x-content-type-options"] == "nosniff", url
            assert r.headers["referrer-policy"] == "no-referrer", url
            assert r.headers["x-frame-options"] == "DENY", url
            assert ("strict-transport-security" in r.headers) is hsts, (url, hsts)
        csp = client.get("/todo/").headers["content-security-policy"]
        assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "'unsafe-eval'" not in csp
        assert "script-src 'self' 'unsafe-inline'" not in csp
    # also on the 404 of the gate itself
    r = pub.get("/chat/")
    assert r.status_code == 404 and r.headers["x-frame-options"] == "DENY" and "strict-transport-security" in r.headers
