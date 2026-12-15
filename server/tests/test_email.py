import smtplib
import sqlite3

import pytest

from conftest import make_item, make_list
from todo_server import admin, db, push

ENV = {
    "TODO_SMTP_HOST": "smtp.test",
    "TODO_SMTP_USER": "me@test",
    "TODO_SMTP_PASSWORD": "secret",
    "TODO_SMTP_FROM": "todo@test",
    "TODO_PUBLIC_URL": "https://todo.test",
    "TODO_TZ": "Europe/Ljubljana",
}


class FakeSMTP:
    instances: list = []
    fail = False

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.sent, self.tls, self.login_args = host, port, [], False, None
        type(self).instances.append(self)

    def __enter__(self):
        if type(self).fail:
            raise OSError("connection refused")
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        self.tls = True

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, msg):
        self.sent.append(msg)


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.instances, FakeSMTP.fail = [], False
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(push, "send_push", lambda *a: None)
    return FakeSMTP


@pytest.fixture
def no_smtp(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)

    def boom(*a, **k):
        raise AssertionError("no SMTP connection expected")

    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    monkeypatch.setattr(smtplib, "SMTP", boom)
    monkeypatch.setattr(push, "send_push", lambda *a: None)


def mails(smtp):
    return [m for i in smtp.instances for m in i.sent]


def set_email(conn, name, addr):
    conn.execute("UPDATE users SET email = ? WHERE username = ?", (addr, name))


def shared(env, ana):
    lid = make_list(ana, name="Home")
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    ana.post(f"/api/lists/{lid}/members", {"username": "cy"})
    return lid, env[2] / "t.db"


def test_migration_adds_columns(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    c = sqlite3.connect(path)
    c.execute("ALTER TABLE items DROP COLUMN remind_email")
    c.execute("ALTER TABLE users DROP COLUMN email")
    c.commit()
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert "remind_email" in {r[1] for r in c.execute("PRAGMA table_info(items)")}
    assert "email" in {r[1] for r in c.execute("PRAGMA table_info(users)")}


def test_sync_remind_email(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, remind_at="2030-01-01T08:00:00Z")
    get = lambda: next(i for i in ana.sync()["items"] if i["id"] == iid)  # noqa: E731
    assert get()["remind_email"] is False
    ana.sync([{"entity": "item", "id": iid, "ts": 2000, "fields": {"remind_email": True}}])
    assert get()["remind_email"] is True
    ana.sync([{"entity": "item", "id": iid, "ts": 1500, "fields": {"remind_email": False}}])  # older loses
    assert get()["remind_email"] is True
    r = ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"remind_email": "yes"}}])
    assert r["rejected"]
    j = make_item(ana, lid, "n", remind_email=True)
    assert next(i for i in ana.sync()["items"] if i["id"] == j)["remind_email"] is True


def test_rest_remind_email(ana):
    lid = make_list(ana)
    r = ana.post("/api/items", {"id": "r1", "list_id": lid, "text": "x", "remind_email": True})
    assert r.json()["remind_email"] is True
    r = ana.patch("/api/items/r1", {"remind_email": False})
    assert r.json()["remind_email"] is False
    assert ana.patch("/api/items/r1", {"remind_email": None}).status_code == 422


def test_user_email_endpoint(tc, conn, ana):
    assert ana.get("/api/me").json()["email"] is None
    r = ana.patch("/api/me", {"email": "  ana@example.com ", "password": "pw-ana"})
    assert r.status_code == 200 and r.json()["email"] == "ana@example.com"
    assert ana.get("/api/me").json()["email"] == "ana@example.com"
    for bad in ("nope", "a@b", "a b@c.d", "a@b.c, d@e.f"):
        assert ana.patch("/api/me", {"email": bad}).status_code == 422
    assert ana.patch("/api/me", {"email": "", "password": "pw-ana"}).json()["email"] is None
    assert tc.patch("/api/me", json={"email": "a@b.cd"}).status_code == 401


def test_email_change_needs_the_current_password(ana, ben, conn):
    assert ana.patch("/api/me", {"email": "a@b.cd"}).status_code == 403  # no password
    assert ana.patch("/api/me", {"email": "a@b.cd", "password": "wrong"}).status_code == 403
    assert ana.patch("/api/me", {"email": "a@b.cd", "password": "pw-ben"}).status_code == 403  # someone else's
    assert ana.get("/api/me").json()["email"] is None
    assert ana.patch("/api/me", {"email": "a@b.cd", "password": "pw-ana"}).json()["email"] == "a@b.cd"
    # the same address again, and other settings, need no password
    assert ana.patch("/api/me", {"email": "a@b.cd"}).status_code == 200
    assert ana.patch("/api/me", {"focus_limit": 3}).status_code == 200
    # clearing the address is a change too
    assert ana.patch("/api/me", {"email": ""}).status_code == 403
    assert ana.patch("/api/me", {"email": "", "password": "pw-ana"}).json()["email"] is None


def test_email_change_password_guesses_are_limited(ana):
    codes = [ana.patch("/api/me", {"email": "a@b.cd", "password": f"x{i}"}).status_code for i in range(7)]
    assert codes[:5] == [403] * 5 and 429 in codes
    assert ana.patch("/api/me", {"email": "a@b.cd", "password": "pw-ana"}).status_code == 429


def test_me_reports_smtp_configured(ana, monkeypatch):
    monkeypatch.delenv("TODO_SMTP_HOST", raising=False)
    assert ana.get("/api/me").json()["email_enabled"] is False
    monkeypatch.setenv("TODO_SMTP_HOST", "smtp.test")
    assert ana.get("/api/me").json()["email_enabled"] is True


def test_admin_set_email(tmp_path, monkeypatch, capsys):
    path = tmp_path / "a.db"
    monkeypatch.setenv("TODO_DB", str(path))
    db.init_db(path)
    c = db.connect(path)
    db.add_user(c, "zed", "pw")
    admin.main(["set-email", "zed", "zed@example.com"])
    assert db.get_user_by_name(c, "zed")["email"] == "zed@example.com"
    admin.main(["set-email", "zed", "--clear"])
    assert db.get_user_by_name(c, "zed")["email"] is None
    for argv in (["set-email", "zed", "bad"], ["set-email", "zed"], ["set-email", "nobody", "a@b.cd"]):
        with pytest.raises(SystemExit):
            admin.main(argv)


def test_email_sent_to_members_with_address(env, ana, smtp):
    lid, path = shared(env, ana)
    conn = env[1]
    set_email(conn, "ana", "ana@example.com")
    set_email(conn, "cy", "cy@example.com")  # ben has none
    make_item(ana, lid, "Dentist", remind_at="2030-01-01T08:00:00Z", remind_email=True, due="2030-01-01", notes="bring card")
    assert push.run_once(path, None, now="2030-01-01T08:00:30Z") == 1
    ms = mails(smtp)
    assert sorted(m["To"] for m in ms) == ["ana@example.com", "cy@example.com"]
    m = ms[0]
    assert m["Subject"] == "Reminder: Dentist" and m["From"] == "todo@test"
    body = m.get_content()
    assert "Dentist" in body and "09:00" in body and "2030-01-01" in body  # 08:00Z is 09:00 local
    assert "bring card" in body and "Home" in body and "https://todo.test" in body
    inst = smtp.instances[0]
    assert (inst.host, inst.port, inst.login_args) == ("smtp.test", 465, ("me@test", "secret"))
    # not twice
    assert push.run_once(path, None, now="2030-01-01T08:05:00Z") == 0
    assert len(mails(smtp)) == 2


def test_starttls_on_587(env, ana, smtp, monkeypatch):
    monkeypatch.setenv("TODO_SMTP_PORT", "587")
    lid, path = shared(env, ana)
    set_email(env[1], "ana", "ana@example.com")
    make_item(ana, lid, "x", remind_at="2030-01-01T08:00:00Z", remind_email=True)
    push.run_once(path, None, now="2030-01-01T09:00:00Z")
    assert smtp.instances[0].port == 587 and smtp.instances[0].tls


def test_no_email_when_flag_off(env, ana, smtp):
    lid, path = shared(env, ana)
    set_email(env[1], "ana", "ana@example.com")
    make_item(ana, lid, "x", remind_at="2030-01-01T08:00:00Z")
    assert push.run_once(path, None, now="2030-01-01T09:00:00Z") == 1
    assert not smtp.instances


def test_non_members_get_no_email(env, ana, smtp):
    lid = make_list(ana)
    set_email(env[1], "ana", "ana@example.com")
    set_email(env[1], "ben", "ben@example.com")
    make_item(ana, lid, "x", remind_at="2030-01-01T08:00:00Z", remind_email=True)
    push.run_once(env[2] / "t.db", None, now="2030-01-01T09:00:00Z")
    assert [m["To"] for m in mails(smtp)] == ["ana@example.com"]


def test_smtp_unset_still_pushes_and_marks(env, ana, no_smtp, monkeypatch, caplog):
    pushed = []
    monkeypatch.setattr(push, "send_push", lambda sub, payload, vapid: pushed.append(payload))
    lid, path = shared(env, ana)
    ana.post("/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/a", "keys": {"p256dh": "P", "auth": "A"}})
    set_email(env[1], "ana", "ana@example.com")
    iid = make_item(ana, lid, "x", remind_at="2030-01-01T08:00:00Z", remind_email=True)
    make_item(ana, lid, "y", remind_at="2030-01-01T08:00:00Z", remind_email=True)
    with caplog.at_level("WARNING"):
        assert push.run_once(path, None, now="2030-01-01T09:00:00Z") == 2
    assert len(pushed) == 2
    assert sum("TODO_SMTP_HOST" in r.message for r in caplog.records) == 1
    row = env[1].execute("SELECT reminded_at FROM items WHERE id = ?", (iid,)).fetchone()
    assert row["reminded_at"] == "2030-01-01T09:00:00Z"


def test_smtp_failure_does_not_block(env, ana, smtp, monkeypatch, caplog):
    pushed = []
    monkeypatch.setattr(push, "send_push", lambda sub, payload, vapid: pushed.append(payload))
    smtp.fail = True
    lid, path = shared(env, ana)
    ana.post("/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/a", "keys": {"p256dh": "P", "auth": "A"}})
    set_email(env[1], "ana", "ana@example.com")
    set_email(env[1], "ben", "ben@example.com")
    iid = make_item(ana, lid, "x", remind_at="2030-01-01T08:00:00Z", remind_email=True)
    with caplog.at_level("WARNING"):
        assert push.run_once(path, None, now="2030-01-01T09:00:00Z") == 1
    assert pushed and sum("email failed" in r.message for r in caplog.records) == 2
    assert env[1].execute("SELECT reminded_at FROM items WHERE id = ?", (iid,)).fetchone()[0]


def test_repeating_task_emails_again_next_time(env, ana, smtp):
    lid, path = shared(env, ana)
    set_email(env[1], "ana", "ana@example.com")
    iid = make_item(ana, lid, "water plants", remind_at="2030-01-01T08:00:00Z", due="2030-01-01",
                    repeat="d:1", remind_email=True)
    push.run_once(path, None, now="2030-01-01T08:00:30Z")
    assert len(mails(smtp)) == 1
    r = ana.patch(f"/api/items/{iid}", {"done": True}).json()  # ticking moves to the next occurrence
    assert r["remind_email"] is True and r["remind_at"] > "2030-01-01T08:00:00Z" and not r["done"]
    push.run_once(path, None, now=r["remind_at"])
    assert len(mails(smtp)) == 2
