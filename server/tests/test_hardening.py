"""Findings of the security review: push endpoints, listener failure, hashing limits, match code,
email change, client-log, size caps, subscription ownership, device rules, user list, no-store."""

import asyncio
import threading

import pytest
from conftest import make_item, make_list, uid
from test_cal_sync import make_cal
from test_public import admin, bearer, poll, pub, public_login, public_token, pushes  # noqa: F401  (fixtures)

from todo_server import app as app_mod, db, gate, links, push

FCM = "https://fcm.googleapis.com/fcm/send/"
KEYS = {"p256dh": "P", "auth": "A"}


def sub(c, endpoint, **extra):
    return c.post("/api/push/subscribe", {"endpoint": endpoint, "keys": KEYS, **extra})


# --- H1: push endpoints ----------------------------------------------------------


@pytest.mark.parametrize("endpoint", [
    "http://fcm.googleapis.com/fcm/send/x",  # not https
    "https://evil.example/push",  # not a push service
    "https://fcm.googleapis.com.evil.example/x",
    "https://evilfcm.googleapis.com/x",
    "https://fcm.googleapis.com@evil.example/x",
    "https://user:pw@fcm.googleapis.com/x",
    "https://fcm.googleapis.com:8443/x",
    "https://127.0.0.1/x",
    "https://169.254.169.254/latest/meta-data",
    "https://localhost/x",
    "https://push.apple.com.evil.example/x",
    "https://apple.com/x",
    "ftp://fcm.googleapis.com/x",
    "not a url",
])
def test_subscribe_refuses_foreign_endpoints(ana, conn, endpoint):
    assert sub(ana, endpoint).status_code == 422
    assert conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 0


@pytest.mark.parametrize("endpoint", [
    FCM + "abc",
    "https://updates.push.services.mozilla.com/wpush/v2/abc",
    "https://autopush.push.services.mozilla.com/x",
    "https://web.push.apple.com/abc",
    "https://wns2-par02p.notify.windows.com/?token=abc",
])
def test_subscribe_accepts_push_services(ana, endpoint):
    assert sub(ana, endpoint).status_code == 200


def test_subscribe_refuses_private_addresses(ana, conn, monkeypatch):
    def private(host):
        raise links.UnsafeURL("non-public address 10.0.0.5")

    monkeypatch.setattr(push, "resolve_host", private)
    r = sub(ana, FCM + "abc")
    assert r.status_code == 422 and "public" in r.json()["detail"]
    assert conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 0


def test_the_real_resolver_refuses_non_public_hosts():
    with pytest.raises(links.UnsafeURL):
        links.resolve_public("127.0.0.1", 443)
    # the endpoint check calls it with the host of the URL
    assert push.host_allowed("https://127.0.0.1/x")


def test_subscribe_length_limits(ana):
    assert sub(ana, FCM + "x" * 1100).status_code == 422
    assert ana.post("/api/push/subscribe", {"endpoint": FCM + "a", "keys": {"p256dh": "P" * 129, "auth": "A"}}).status_code == 422
    assert ana.post("/api/push/subscribe", {"endpoint": FCM + "a", "keys": {"p256dh": "P", "auth": "A" * 65}}).status_code == 422
    assert sub(ana, FCM + "x" * 900).status_code == 200


def test_ten_subscriptions_per_user_oldest_dropped(ana, ben, conn):
    for i in range(12):
        assert sub(ana, FCM + f"a{i}").status_code == 200
    sub(ben, FCM + "b0")
    eps = [r[0] for r in conn.execute("SELECT endpoint FROM push_subs WHERE user_id = ? ORDER BY rowid", (ana.user["id"],))]
    assert eps == [FCM + f"a{i}" for i in range(2, 12)]
    assert conn.execute("SELECT COUNT(*) FROM push_subs WHERE user_id = ?", (ben.user["id"],)).fetchone()[0] == 1
    # resending one of them does not push anything out
    assert sub(ana, FCM + "a5").status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM push_subs WHERE user_id = ?", (ana.user["id"],)).fetchone()[0] == 10


def test_send_push_refuses_a_foreign_host_even_when_stored(monkeypatch):
    called = []
    monkeypatch.setattr(push, "webpush", lambda **kw: called.append(kw))
    with pytest.raises(ValueError):
        push.send_push({"endpoint": "http://10.0.0.1/x", "p256dh": "P", "auth": "A"}, {}, None)
    assert called == []


# --- L3: no taking over another user's subscription ---------------------------------


def test_subscribe_cannot_move_a_subscription(ana, ben, conn):
    assert sub(ana, FCM + "mine", app="todo").status_code == 200
    assert sub(ben, FCM + "mine").status_code == 409
    row = conn.execute("SELECT * FROM push_subs").fetchone()
    assert row["user_id"] == ana.user["id"] and row["p256dh"] == "P" and row["app"] == "todo"
    # the owner may update it
    assert ana.post("/api/push/subscribe", {"endpoint": FCM + "mine", "keys": {"p256dh": "Q", "auth": "B"}}).status_code == 200
    assert conn.execute("SELECT p256dh FROM push_subs").fetchone()[0] == "Q"


# --- H1/M5: test reminders ---------------------------------------------------------------


def test_reminder_test_is_rate_limited(ana, ben, monkeypatch):
    monkeypatch.setattr(push, "send_push", lambda *a: None)
    sub(ana, FCM + "a")
    codes = [ana.post("/api/cal/reminders/test", {}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert ben.post("/api/cal/reminders/test", {}).status_code == 200  # per user


def test_reminder_test_sends_after_the_answer(env, ana):
    """Push and mail go out in a background task: the response is complete before they start."""
    tc, conn, tmp = env
    sub(ana, FCM + "a")
    events = []
    orig = push.notify_user
    push.notify_user = lambda *a, **k: events.append("push")
    try:
        async def call():
            async def receive():
                return {"type": "http.request", "body": b"{}", "more_body": False}

            async def send(m):
                if m["type"] == "http.response.body" and not m.get("more_body"):
                    events.append("response")

            scope = {"type": "http", "method": "POST", "path": "/api/cal/reminders/test", "raw_path": b"/api/cal/reminders/test",
                     "query_string": b"", "root_path": "", "scheme": "http", "http_version": "1.1",
                     "headers": [(b"authorization", f"Bearer {ana.token}".encode()), (b"content-type", b"application/json")],
                     "client": ("1.2.3.4", 1), "server": ("x", 80)}
            await tc.app(scope, receive, send)

        asyncio.run(call())
    finally:
        push.notify_user = orig
    assert events == ["response", "push"]


# --- M1: public listener failure ----------------------------------------------------------


class FakeServer:
    def __init__(self, outcome):
        self.outcome = outcome
        self.served = 0

    async def serve(self):
        self.served += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome


def test_public_failure_does_not_stop_the_main_listener(caplog):
    servers = [FakeServer(SystemExit(1)), FakeServer(OSError("address in use")), FakeServer(None)]
    made = []

    def make():
        made.append(servers[len(made)])
        return made[-1]

    async def run():
        main = asyncio.create_task(asyncio.sleep(0.5))  # the main listener, still running
        await app_mod.keep_public_running(make, main.done, retry_sec=0.05, tick=0.01)
        assert not main.done()  # nothing of this stopped it
        main.cancel()

    asyncio.run(run())
    assert [s.served for s in servers] == [1, 1, 1]  # retried until it started
    assert "public listener failed" in caplog.text


def test_public_retry_stops_when_the_main_listener_stops():
    async def run():
        main = asyncio.create_task(asyncio.sleep(0.05))
        n = []

        def make():
            n.append(1)
            return FakeServer(SystemExit(1))

        await asyncio.wait_for(app_mod.keep_public_running(make, main.done, retry_sec=60, tick=0.01), 5)
        return len(n)

    assert asyncio.run(run()) == 1


def test_public_server_has_a_concurrency_limit():
    assert 1 <= app_mod.PUBLIC_MAX_CONCURRENCY <= 100


# --- M2: password hashing limits ---------------------------------------------------------------


def test_hashing_slots_full_answers_429_at_once(tc, ana):
    slots = tc.app.state.hash_slots
    held = [slots.acquire(blocking=False) for _ in range(app_mod.HASH_SLOTS)]
    assert all(held)
    try:
        r = tc.post("/api/login", json={"username": "ben", "password": "pw-ben"})
        assert r.status_code == 429 and "retry-after" in r.headers
        assert tc.post("/api/login", json={"username": "ben", "password": "wrong"}).status_code == 429
    finally:
        for _ in held:
            slots.release()
    assert tc.post("/api/login", json={"username": "ben", "password": "pw-ben"}).status_code == 200  # nothing was counted against ben


def test_slots_are_released_after_every_attempt(tc):
    for _ in range(app_mod.HASH_SLOTS + 2):
        tc.post("/api/login", json={"username": "ben", "password": "wrong"})
    assert tc.post("/api/login", json={"username": "cy", "password": "pw-cy"}).status_code == 200


def test_attempts_in_flight_count_against_the_limit():
    t = gate.LoginThrottle(user_limit=5, ip_limit=10)
    assert [t.begin("ben", "ip1") for _ in range(5)] == [0] * 5  # five at once from one address
    assert t.begin("ben", "ip1") > 0  # the sixth is turned away before it is hashed
    for _ in range(5):
        t.end("ben", "ip1")
    assert t.begin("ben", "ip1") == 0  # finished attempts without a failure free the room
    t.end("ben", "ip1")


def test_burst_of_parallel_guesses_is_cut_off(tc, monkeypatch):
    """Nine threads at once: three get into the password check, the other six are turned away at once."""
    gate_open, inside, codes = threading.Event(), threading.Semaphore(0), []

    def slow_verify(h, pw):
        inside.release()
        gate_open.wait(5)
        return False

    monkeypatch.setattr(db, "verify_password", slow_verify)

    def attempt(i):
        codes.append(tc.post("/api/login", json={"username": f"u{i}", "password": "x"}).status_code)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(9)]
    for t in threads:
        t.start()
    for _ in range(app_mod.HASH_SLOTS):
        assert inside.acquire(timeout=5)
    for t in threads:
        t.join(0.05)
    assert codes.count(429) == 6  # answered while the three are still hashing
    gate_open.set()
    for t in threads:
        t.join(10)
    assert sorted(codes) == [401] * 3 + [429] * 6


# --- M4: match code --------------------------------------------------------------------------


def test_match_code_in_answer_pending_list_and_push(pub, admin, pushes):
    ua = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/126.0 Mobile Safari/537.36"
    r = pub.post("/api/login", json={"username": "ben", "password": "pw-ben", "device": "Totally Trusted Admin PC"},
                 headers={"User-Agent": ua})
    assert r.status_code == 202
    started = r.json()
    code = started["code"]
    assert len(code) == 6 and code.isdigit()
    row = admin.get("/api/admin/pending").json()[0]
    assert row["code"] == code
    assert row["ua"] == "Android Chrome"  # what the server saw
    assert row["named"] == "Totally Trusted Admin PC"  # what the device said about itself
    assert f"code {code[:3]} {code[3:]}" in pushes[0][1]["body"]
    assert poll(pub, started).json() == {"status": "pending", "expires_at": started["expires_at"], "code": code}
    assert "code" not in pub.get("/api/me", headers=bearer("x")).text


def test_match_codes_differ_between_requests(pub, pushes):
    codes = {public_login(pub).json()["code"] for _ in range(4)}
    assert len(codes) > 1


def test_unnamed_device_shows_the_user_agent_only(pub, admin, pushes):
    pub.post("/api/login", json={"username": "ben", "password": "pw-ben"}, headers={"User-Agent": "Firefox/120.0 Windows"})
    row = admin.get("/api/admin/pending").json()[0]
    assert row["named"] is None and row["ua"] == "Windows Firefox" and row["label"] == "Windows Firefox"


def test_token_gets_the_device_name_or_the_user_agent(pub, admin, pushes):
    t = public_token(pub, admin, device="phone")
    devs = pub.get("/api/me/devices", headers=bearer(t)).json()
    assert next(d for d in devs if d["current"])["label"] == "phone"


# --- M5: email -------------------------------------------------------------------------------


def test_email_change_on_public_needs_the_password_too(pub, admin, pushes):
    t = public_token(pub, admin)
    assert pub.patch("/api/me", json={"email": "x@y.zz"}, headers=bearer(t)).status_code == 403
    r = pub.patch("/api/me", json={"email": "x@y.zz", "password": "pw-ben"}, headers=bearer(t))
    assert r.status_code == 200 and r.json()["email"] == "x@y.zz"


# --- L1: client-log -----------------------------------------------------------------------------


def test_client_log_needs_a_token_on_the_public_listener(tc, pub, admin, pushes, caplog):
    assert pub.post("/api/client-log", json={"msg": "boom"}).status_code == 401
    assert pub.post("/api/client-log", json={"msg": "boom"}, headers=bearer("bogus")).status_code == 401
    t = public_token(pub, admin)
    assert pub.post("/api/client-log", json={"msg": "boom"}, headers=bearer(t)).status_code == 200
    assert "boom" in caplog.text
    assert tc.post("/api/client-log", json={"msg": "boom"}).status_code == 200  # tailnet: as before


def test_client_log_is_rate_limited_on_both(tc, pub, admin, pushes):
    t = public_token(pub, admin)
    assert [tc.post("/api/client-log", json={}).status_code for _ in range(32)].count(429) == 2
    assert [pub.post("/api/client-log", json={}, headers=bearer(t)).status_code for _ in range(32)].count(429) >= 1


# --- L2: caps ------------------------------------------------------------------------------------------


def test_text_notes_and_names_have_caps(ana):
    lid = make_list(ana)
    ok = ana.sync([{"entity": "item", "id": uid(), "ts": 1, "fields": {"list_id": lid, "text": "x" * 10_000, "notes": "n" * 50_000}}])
    assert ok["rejected"] == []
    for fields in ({"text": "x" * 10_001}, {"text": "t", "notes": "n" * 50_001}):
        r = ana.sync([{"entity": "item", "id": uid(), "ts": 1, "fields": {"list_id": lid, **fields}}])
        assert len(r["rejected"]) == 1 and r["rejected"][0]["reason"].startswith("invalid value")
    r = ana.sync([{"entity": "list", "id": uid(), "ts": 1, "fields": {"name": "n" * 201, "kind": "tasks"}}])
    assert len(r["rejected"]) == 1
    assert ana.sync([{"entity": "list", "id": uid(), "ts": 1, "fields": {"name": "n" * 200, "kind": "tasks"}}])["rejected"] == []


def test_rest_endpoints_have_the_same_caps(ana):
    lid = make_list(ana)
    assert ana.post("/api/items", {"id": uid(), "list_id": lid, "text": "x" * 10_001}).status_code == 422
    assert ana.post("/api/items", {"id": uid(), "list_id": lid, "text": "t", "notes": "n" * 50_001}).status_code == 422
    assert ana.post("/api/items", {"id": uid(), "list_id": lid, "text": "t", "waiting_for": "w" * 201}).status_code == 422
    iid = make_item(ana, lid)
    assert ana.patch(f"/api/items/{iid}", {"text": "x" * 10_001}).status_code == 422
    assert ana.patch(f"/api/items/{iid}", {"notes": "n" * 50_001}).status_code == 422
    assert ana.patch(f"/api/items/{iid}", {"text": "x" * 10_000}).status_code == 200
    assert ana.post("/api/lists", {"name": "n" * 201, "kind": "tasks"}).status_code == 422
    assert ana.patch(f"/api/lists/{lid}", {"name": "n" * 201}).status_code == 422
    assert ana.post("/api/lists", {"name": "n" * 200, "kind": "tasks"}).status_code == 200


def test_waiting_for_is_cut_to_200(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, state="waiting", waiting_for="w" * 500)
    row = next(i for i in ana.sync()["items"] if i["id"] == iid)
    assert len(row["waiting_for"]) == 200


def test_sync_change_count_is_capped(ana):
    lid = make_list(ana)
    mk = lambda n: [{"entity": "item", "id": uid(), "ts": 1, "fields": {"list_id": lid, "text": "t"}} for _ in range(n)]  # noqa: E731
    assert ana.post("/api/sync", {"changes": mk(2001)}).status_code == 422
    assert ana.post("/api/sync", {"changes": mk(2000)}).status_code == 200
    assert ana.post("/api/cal/sync", {"changes": [{}] * 2001}).status_code == 422


# --- L4: store set per user ---------------------------------------------------------------------------


def test_store_set_is_per_user_also_on_public(pub, admin, pushes):
    t = public_token(pub, admin)
    r = pub.put("/api/store-set", json={"stores": ["Lidl"]}, headers=bearer(t))
    assert r.status_code == 200
    assert admin.get("/api/store-set").json() == ["dm", "Lidl", "Hofer", "Spar", "Mercator"]  # ana's own is untouched
    assert pub.get("/api/store-set", headers=bearer(t)).json() == ["Lidl"]


def test_a_new_store_on_an_item_extends_only_the_senders_set(ana, ben):
    lid = make_list(ana, kind="shopping")
    make_item(ana, lid, store="NewShop")
    assert "NewShop" in ana.get("/api/store-set").json()
    assert "NewShop" not in ben.get("/api/store-set").json()


# --- L5: devices ---------------------------------------------------------------------------------------------


def test_public_token_ends_public_devices_and_itself_but_not_tailnet_ones(pub, admin, login, pushes):
    tail = login("ben")
    t1 = public_token(pub, admin, device="one")
    t2 = public_token(pub, admin, device="two")
    devs = pub.get("/api/me/devices", headers=bearer(t1)).json()
    two = next(d for d in devs if d["label"] == "two")
    tail_dev = next(d for d in devs if d["route"] == "tailnet")
    assert tail_dev["last_ip"] is None and two["last_ip"] == "testclient"
    assert pub.delete(f"/api/me/devices/{tail_dev['id']}", headers=bearer(t1)).status_code == 404
    assert tail.get("/api/me").status_code == 200
    assert pub.delete(f"/api/me/devices/{two['id']}", headers=bearer(t1)).status_code == 200
    assert pub.get("/api/me", headers=bearer(t2)).status_code == 401
    own = next(d for d in pub.get("/api/me/devices", headers=bearer(t1)).json() if d["current"])
    assert pub.delete(f"/api/me/devices/{own['id']}", headers=bearer(t1)).status_code == 200
    # the tailnet sees everything of its own, including addresses
    assert tail.delete(f"/api/me/devices/{tail_dev['id']}").status_code == 200


def test_tailnet_device_list_shows_addresses(login):
    ben = login("ben")
    assert ben.get("/api/me/devices").json()[0]["last_ip"] is not None


# --- L7: user list ---------------------------------------------------------------------------------------------


def test_public_user_list_only_has_people_who_share_something(pub, admin, login, pushes):
    t = public_token(pub, admin, "ben")
    names = lambda c: {u["username"] for u in c.json()}  # noqa: E731
    assert names(pub.get("/api/users", headers=bearer(t))) == {"ben"}
    assert names(login("cy").get("/api/users")) == {"ana", "ben", "cy"}  # the tailnet sees everyone
    # share a list with cy
    ben = login("ben")
    lid = make_list(ben)
    assert ben.post(f"/api/lists/{lid}/members", {"username": "cy"}).status_code == 200
    assert names(pub.get("/api/users", headers=bearer(t))) == {"ben", "cy"}
    # a calendar shared with ana
    cid = make_cal(ben)
    assert ben.post(f"/api/cal/calendars/{cid}/members", {"username": "ana"}).status_code == 200
    assert names(pub.get("/api/users", headers=bearer(t))) == {"ben", "cy", "ana"}


def test_calendar_member_by_user_id_or_username(ana, ben):
    cid = make_cal(ana)
    assert ana.post(f"/api/cal/calendars/{cid}/members", {}).status_code == 422
    assert ana.post(f"/api/cal/calendars/{cid}/members", {"username": "nobody"}).status_code == 404
    assert ana.post(f"/api/cal/calendars/{cid}/members", {"user_id": ben.user["id"]}).status_code == 200


# --- L8: no-store -----------------------------------------------------------------------------------------------


def test_api_answers_are_no_store_on_the_public_listener(tc, pub, admin, pushes):
    t = public_token(pub, admin)
    for r in (pub.get("/api/me", headers=bearer(t)), pub.get("/api/me"), pub.get("/api/users", headers=bearer(t)),
              public_login(pub, "ben", "wrong")):
        assert r.headers["cache-control"] == "no-store", r.request.url
    assert "no-store" not in tc.get("/api/me").headers.get("cache-control", "")


# --- M3 support: what the log shows on public logins ----------------------------------------------------------------


def test_public_login_logs_client_and_forwarded_header(pub, pushes, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="todo_server.auth")
    pub.post("/api/login", json={"username": "ben", "password": "pw-ben"}, headers={"X-Forwarded-For": "203.0.113.9"})
    assert "client=testclient" in caplog.text and "x-forwarded-for='203.0.113.9'" in caplog.text
