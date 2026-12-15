"""Security audit fixes, one focused test each."""

import json
import sqlite3

import pytest
from conftest import make_item, make_list, uid
from test_cal_sync import make_cal

from todo_server import db


def raw_sync(tc, c, body: str, path="/api/sync"):
    return tc.post(path, content=body, headers={**c.h, "Content-Type": "application/json"})


# --- 2: finite numbers -----------------------------------------------------------------

def test_infinite_position_does_not_break_the_list(tc, ana):
    lid = make_list(ana)
    body = ('{"since":0,"changes":[{"entity":"item","id":"i1","ts":5,"fields":{"list_id":"%s","text":"a","position":1e999}},'
            '{"entity":"item","id":"i2","ts":5,"fields":{"list_id":"%s","text":"b","position":2}}]}') % (lid, lid)
    r = raw_sync(tc, ana, body)
    assert r.status_code == 200
    assert [x["id"] for x in r.json()["rejected"]] == ["i1"]  # only the bad value's change is refused
    assert ana.sync()["items"]  # later syncs of the list still work
    for bad in ('{"since":1e999}', '{"since":100000000000000000000000}'):
        assert raw_sync(tc, ana, bad).status_code == 422


def test_calendar_numbers_must_be_finite_and_small(tc, ana):
    cal = make_cal(ana)
    ch = {"entity": "event", "id": uid(), "ts": 10 ** 30,
          "fields": {"calendar_id": cal, "title": "x", "start": "2026-10-10", "end": "2026-10-10", "all_day": True}}
    r = ana.post("/api/cal/sync", {"since": 0, "changes": [ch]})
    assert r.status_code == 200 and r.json()["rejected"]
    assert raw_sync(tc, ana, '{"since":1e999}', "/api/cal/sync").status_code == 422


def test_startup_cleans_infinite_positions(tmp_path):
    path = tmp_path / "x.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO lists (id, name, kind, position, deleted, rev, field_ts) VALUES ('l','n','tasks',?,0,1,'{}')", (float("inf"),))
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert c.execute("SELECT position FROM lists WHERE id='l'").fetchone()[0] < 1e15


# --- 3: real dates and times, jobs survive one bad row ----------------------------------

from datetime import UTC, datetime  # noqa: E402

from test_cal_reminders import SUB, subscribe, utc  # noqa: E402,F401
from test_cal_sync import csync, ev  # noqa: E402
from todo_server import push as push_mod  # noqa: E402
from todo_server.cal import reminders  # noqa: E402


@pytest.mark.parametrize("start", ["2026-05-03T25:00:00Z", "2026-05-03T10:61:00Z", "2026-02-30", "2026-05-03T25:00:00+01:00"])
def test_impossible_event_times_are_refused(ana, start):
    cid = make_cal(ana)
    r = csync(ana, [ev(uid(), cid, start=start, end=start, all_day=len(start) == 10)])
    assert r["rejected"] and "start" in r["rejected"][0]["reason"]


def test_unknown_zone_name_is_dropped_not_the_event(ana):
    cid = make_cal(ana)
    eid = uid()
    assert not csync(ana, [ev(eid, cid, tz="Mars/Olympus")])["rejected"]
    assert next(e for e in csync(ana)["events"] if e["id"] == eid)["tz"] is None


def test_todo_dates_must_exist(ana):
    lid = make_list(ana)
    for k in ("due", "state_date"):
        r = ana.sync([{"entity": "item", "id": uid(), "ts": 5, "fields": {"list_id": lid, "text": "a", k: "2026-13-45"}}])
        assert r["rejected"], k


def test_reminder_job_survives_a_bad_event(env, ana, monkeypatch):
    calls = []
    monkeypatch.setattr(push_mod, "send_push", lambda sub, payload, vapid: calls.append(payload["title"]))
    subscribe(ana)
    cid = make_cal(ana)
    good = uid()
    assert not csync(ana, [ev(good, cid)])["rejected"]
    # rows stored before the check existed
    env[1].execute(
        "INSERT INTO events (id, calendar_id, title, all_day, dt_start, dt_end, rev, field_ts) "
        "VALUES ('bad', ?, 'Bad', 0, '2026-05-03T25:00:00Z', '2026-05-03T26:00:00Z', 1, '{}')", (cid,))
    env[1].execute(
        "INSERT INTO events (id, calendar_id, title, all_day, dt_start, dt_end, rev, field_ts) "
        "VALUES ('bad2', ?, 'Bad2', 0, '2026-05-03T09:55:00Z', 'nonsense', 1, '{}')", (cid,))
    assert reminders.run_once(env[2] / "t.db", None, utc(2026, 5, 3, 9, 52)) == 1
    assert calls == ["Lunch"]


# --- 8: snooze needs current membership ------------------------------------------------

def test_snooze_after_leaving_the_calendar(env, ana, ben, monkeypatch):
    calls = []
    monkeypatch.setattr(push_mod, "send_push", lambda sub, payload, vapid: calls.append(sub["endpoint"]))
    subscribe(ben, "ben")
    cid = make_cal(ana)
    assert ana.post(f"/api/cal/calendars/{cid}/members", {"user_id": ben.user["id"]}).status_code == 200
    eid = uid()
    csync(ana, [ev(eid, cid)])
    assert reminders.run_once(env[2] / "t.db", None, utc(2026, 5, 3, 9, 52)) == 1
    occ = "2026-05-03T10:00:00Z"
    assert ben.post("/api/cal/reminders/snooze", {"event_id": eid, "occ": occ, "minutes": 10}).status_code == 200
    assert ana.delete(f"/api/cal/calendars/{cid}/members/{ben.user['id']}").status_code == 200
    env[1].execute("UPDATE cal_reminders_sent SET snooze_until = 1")
    assert reminders.run_once(env[2] / "t.db", None, utc(2026, 5, 3, 10, 2)) == 0  # already left: no second push
    assert len(calls) == 1
    assert ben.post("/api/cal/reminders/snooze", {"event_id": eid, "occ": occ, "minutes": 10}).status_code == 404


# --- 4: files are for the owner only -----------------------------------------------------

def test_database_files_become_private(tmp_path):
    import os
    import stat

    path = tmp_path / "p.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("PRAGMA journal_mode = WAL")
    c.execute("CREATE TABLE IF NOT EXISTS zz (a)")
    c.execute("INSERT INTO zz VALUES (1)")  # leaves -wal and -shm behind while open
    for suffix in ("", "-wal", "-shm"):
        os.chmod(str(path) + suffix, 0o644)
    db.init_db(path)
    for suffix in ("", "-wal", "-shm"):
        f = str(path) + suffix
        assert os.path.exists(f) and stat.S_IMODE(os.stat(f).st_mode) == 0o600, f
    c.close()


def test_admin_command_creates_a_private_database(tmp_path):
    import os
    import stat
    import subprocess
    import sys

    code = "import os; os.umask(0o022); from todo_server import admin; admin.main(['list-users'])"
    subprocess.run([sys.executable, "-c", code], env={**os.environ, "TODO_DB": str(tmp_path / "d" / "a.db")}, check=True,
                   capture_output=True)
    assert stat.S_IMODE(os.stat(tmp_path / "d" / "a.db").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tmp_path / "d").st_mode) == 0o700


# --- 5: public listener: slow bodies, slow headers, per-address cap ---------------------

import asyncio  # noqa: E402
import socket  # noqa: E402

import uvicorn  # noqa: E402
from cal_async import sync as run_async  # noqa: E402

from todo_server import gate  # noqa: E402
from todo_server.app import create_app  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def public_server(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "PUBLIC_BODY_SEC", 0.5)
    monkeypatch.setattr(gate.PublicProtocol, "HEADER_SEC", 0.5)
    app = create_app(tmp_path / "s.db", tmp_path / "web")
    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(gate.mark_public(app), host="127.0.0.1", port=port, lifespan="off",
                                        http=gate.PublicProtocol, limit_concurrency=9, log_level="error"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    return srv, task, port


async def read_all(reader, timeout):
    try:
        return await asyncio.wait_for(reader.read(), timeout)
    except TimeoutError:
        return None


@run_async
async def test_stuck_bodies_and_headers_do_not_block_the_public_port(tmp_path, monkeypatch):
    srv, task, port = await public_server(tmp_path, monkeypatch)
    try:
        socks = []
        for i in range(8):  # as many as the listener lets in at once
            r, w = await asyncio.open_connection("127.0.0.1", port)
            if i % 2:
                w.write(b"POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{")
            else:
                w.write(b"POST /api/lo")  # never finishes its headers
            await w.drain()
            socks.append((r, w, i))
        await asyncio.sleep(1.5)
        for r, w, i in socks:
            data = await read_all(r, 2)
            if i % 2:
                assert data is not None and data.startswith(b"HTTP/1.1 408"), data
            else:
                assert data == b""  # closed by the server
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b'POST /api/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
        await w.drain()
        data = await read_all(r, 3)
        assert data and data.split(b" ")[1] in (b"401", b"422", b"400")  # answered by the app
    finally:
        srv.should_exit = True
        await task


@run_async
async def test_open_requests_per_address_are_capped_but_not_for_the_local_proxy():
    release = asyncio.Event()

    async def app(scope, receive, send):
        await release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    g = gate.Gate(app, per_address=2)
    statuses = {}

    async def call(name, client):
        out = []

        async def send(m):
            if m["type"] == "http.response.start":
                out.append(m["status"])

        scope = {"type": "http", "method": "GET", "path": "/todo/", "headers": [], "todo_public": True, "client": (client, 1)}
        await g(scope, None, send)
        statuses[name] = out[0]

    tasks = [asyncio.create_task(call(f"remote{i}", "9.9.9.9")) for i in range(3)]
    tasks += [asyncio.create_task(call(f"local{i}", "127.0.0.1")) for i in range(4)]
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.gather(*tasks)
    assert sorted(v for k, v in statuses.items() if k.startswith("remote")) == [200, 200, 429]
    assert all(v == 200 for k, v in statuses.items() if k.startswith("local"))


# --- 6: the OAuth callback must come from the browser that started the flow --------------

from test_cal_sources import fake, oauth  # noqa: E402,F401  (fixtures)


def test_oauth_callback_needs_the_starting_browser(ana, tc, fake, oauth, monkeypatch):  # noqa: F811
    monkeypatch.delenv("TODO_PUBLIC_URL")  # the callback host is then the host the app was opened on
    r = ana.get("/api/cal/oauth/google/start")
    cookie = [v for k, v in r.headers.multi_items() if k == "set-cookie"][0].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=600" in cookie and "path=/api/cal/oauth/" in cookie
    state = oauth["state"]
    other = tc.__class__(tc.app)  # a browser without that cookie
    bad = other.get(f"/api/cal/oauth/google/callback?code=c&state={state}", follow_redirects=False)
    assert bad.status_code == 400 and "another browser" in bad.text
    assert ana.get("/api/cal/sources").json() == []
    ana.get("/api/cal/oauth/google/start")  # the first state was used up by the failed try
    good = tc.get(f"/api/cal/oauth/google/callback?code=c&state={oauth['state']}", follow_redirects=False)
    assert good.status_code == 302 and good.headers["location"] == "/calendar/#sources"
    assert len(ana.get("/api/cal/sources").json()) == 1


# --- 9: password reset ends logins and push subscriptions -------------------------------

from conftest import Client  # noqa: E402
from test_public import pub  # noqa: E402,F401,F811

KEYS_ = {"p256dh": "P", "auth": "A"}
EP = "https://fcm.googleapis.com/fcm/send/"


def sub_on(c, name):
    assert c.post("/api/push/subscribe", {"endpoint": EP + name, "keys": KEYS_}).status_code == 200


def second_device(tc, name):
    r = tc.post("/api/login", json={"username": name, "password": "pw-" + name, "device": "other"})
    return Client(tc, r.json()["token"], r.json()["user"])


def test_admin_reset_ends_logins_and_push_of_that_user(tc, conn, ana, ben):
    db.set_admin(conn, ana.user["id"], True)
    ben2 = second_device(tc, "ben")
    sub_on(ben, "b1")
    sub_on(ben2, "b2")
    sub_on(ana, "a1")
    from todo_server import bridge
    bridge.set_key(conn, ben.user["id"])
    assert ana.post(f"/api/admin/users/{ben.user['id']}/password", {"password": "new"}).status_code == 200
    assert ben.get("/api/me").status_code == 401 and ben2.get("/api/me").status_code == 401
    assert conn.execute("SELECT COUNT(*) FROM push_subs WHERE user_id = ?", (ben.user["id"],)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM push_subs WHERE user_id = ?", (ana.user["id"],)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM bridge_keys WHERE user_id = ?", (ben.user["id"],)).fetchone()[0] == 1


def test_changing_own_password_keeps_only_this_device(tc, conn, ana):
    db.set_admin(conn, ana.user["id"], True)
    other = second_device(tc, "ana")
    sub_on(ana, "mine")
    sub_on(other, "theirs")
    assert ana.post(f"/api/admin/users/{ana.user['id']}/password", {"password": "new"}).status_code == 200
    assert ana.get("/api/me").status_code == 200 and other.get("/api/me").status_code == 401
    assert [r[0] for r in conn.execute("SELECT endpoint FROM push_subs")] == [EP + "mine"]


def test_todo_admin_passwd_ends_logins_and_names_the_bridge_key(tc, conn, ana, ben, monkeypatch, capsys):
    from todo_server import admin, bridge

    sub_on(ben, "b1")
    bridge.set_key(conn, ben.user["id"])
    monkeypatch.setenv("TODO_DB", str(conn.execute("PRAGMA database_list").fetchone()[2]))
    monkeypatch.setattr(admin, "_ask_password", lambda: "newpw")
    admin.main(["passwd", "ben"])
    out = capsys.readouterr().out
    assert "bridge key" in out and "still works" in out
    assert ben.get("/api/me").status_code == 401
    assert conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 0


# --- 11: separate hashing slots per listener ----------------------------------------------

def test_public_flood_does_not_use_the_tailnet_hash_slots(tc, pub):
    from todo_server import accounts

    held = [tc.app.state.hash_slots_public.acquire(blocking=False) for _ in range(accounts.HASH_SLOTS)]
    assert all(held)
    assert tc.post("/api/login", json={"username": "ben", "password": "pw-ben"}).status_code == 200


# --- 14: push subscriptions follow their token; a stranger cannot lock a user out --------

def test_logout_and_device_revoke_remove_their_subscription(tc, conn, ana):
    other = second_device(tc, "ana")
    sub_on(ana, "one")
    sub_on(other, "two")
    assert other.post("/api/logout").status_code == 200
    assert [r[0] for r in conn.execute("SELECT endpoint FROM push_subs")] == [EP + "one"]
    third = second_device(tc, "ana")
    sub_on(third, "three")
    dev = next(d for d in ana.get("/api/me/devices").json() if d["label"] == "other" and not d["current"])
    assert ana.delete(f"/api/me/devices/{dev['id']}").status_code == 200
    assert [r[0] for r in conn.execute("SELECT endpoint FROM push_subs")] == [EP + "one"]


def test_stranger_cannot_lock_a_user_out_from_other_addresses():
    t = gate.LoginThrottle()
    for _ in range(5):
        t.fail("ana", "6.6.6.6")  # the stranger guesses
    assert t.retry_after("ana", "6.6.6.6") > 0
    assert t.retry_after("ana", "1.1.1.1") == 0  # ana, from her own address, is not locked
    assert t.begin("ana", "1.1.1.1") == 0
    t.end("ana", "1.1.1.1")
    for i in range(60):  # a spread-out attack does lock, for at most five minutes
        t.fail("ana", f"10.0.0.{i}")
    assert 0 < t.retry_after("ana", "1.1.1.1") <= 301


# --- 10: the calendar sync lists users like /api/users does ---------------------------------

from test_public import bearer, public_token  # noqa: E402
from test_public import admin, pushes  # noqa: E402,F401,F811


def test_public_calendar_sync_lists_only_known_people(tc, pub, admin, pushes):
    t = public_token(pub, admin, "ben")
    names = lambda users: sorted(u["username"] for u in users)  # noqa: E731
    r = pub.post("/api/cal/sync", json={"since": 0, "changes": []}, headers=bearer(t))
    assert names(r.json()["users"]) == ["ben"]  # ana and cy are strangers to ben
    assert names(tc.post("/api/cal/sync", json={"since": 0, "changes": []}, headers=admin.h).json()["users"]) == ["ana", "ben", "cy"]
    assert names(pub.get("/api/users", headers=bearer(t)).json()) == ["ben"]


# --- 12: /reset from another website only shows a button -------------------------------------

@pytest.mark.parametrize("headers,wipes", [
    ({}, True),  # an old browser without the headers
    ({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "document"}, True),  # the error bar link
    ({"Sec-Fetch-Site": "none", "Sec-Fetch-Dest": "document"}, True),  # typed or bookmarked
    ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"}, False),  # a link on another website
    ({"Sec-Fetch-Site": "same-site", "Sec-Fetch-Dest": "document"}, False),
    ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"}, False),
    ({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "iframe"}, False),
])
def test_reset_clears_data_only_when_asked_here(tc, headers, wipes):
    r = tc.get("/reset", headers=headers)
    assert r.status_code == 200 and "sec-fetch-site" in r.headers["vary"].lower()
    assert ("clear-site-data" in r.headers) is wipes
    assert ("<button" in r.text) is not wipes
    assert ("<script" in r.text) is wipes


# --- private listener body limit, access log ---------------------------------

def test_private_listener_refuses_big_bodies_and_logs_no_query(tc, ana):
    import logging
    big = {"content-length": str(9 * 1024 * 1024)}
    r = tc.post("/api/sync", headers={**ana.h, **big}, content=b"{}")
    assert r.status_code == 413
    r = tc.post("/api/login", content=b"x" * 70_000, headers={"content-type": "application/json"})
    assert r.status_code == 413
    r = tc.post("/api/sync", headers=ana.h, json={"since": 0, "changes": []})
    assert r.status_code == 200

    from todo_server import gate
    gate.hide_query_in_access_log()
    seen = []

    class H(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    lg = logging.getLogger("uvicorn.access")
    h = H()
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        lg.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/api/x?token=SECRET", "1.1", 200)
    finally:
        lg.removeHandler(h)
    assert seen and "SECRET" not in seen[0] and "/api/x" in seen[0]


@run_async
async def test_body_in_a_second_packet_does_not_cut_a_slow_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(gate.PublicProtocol, "HEADER_SEC", 0.3)

    async def app(scope, receive, send):
        while (await receive()).get("more_body"):
            pass
        await asyncio.sleep(0.8)  # longer than the header deadline
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})

    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", http=gate.PublicProtocol, log_level="error"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    try:
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"POST /x HTTP/1.1\r\nHost: x\r\nConnection: close\r\nContent-Length: 2\r\n\r\n")
        await w.drain()
        await asyncio.sleep(0.1)
        w.write(b"{}")
        await w.drain()
        data = await read_all(r, 3)
        assert data.startswith(b"HTTP/1.1 200") and data.endswith(b"ok"), data
        w.close()
    finally:
        srv.should_exit = True
        await task
