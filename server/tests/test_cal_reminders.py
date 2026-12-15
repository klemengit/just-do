"""Calendar reminders: settings, precedence, recurrence, dedupe, mute, sharing, all-day timing."""

from datetime import UTC, date, datetime

import pytest
from conftest import uid
from test_cal_sync import cal, csync, ev, get_ev, make_cal

from todo_server import push
from todo_server.cal import reminders

SUB = {"endpoint": "https://fcm.googleapis.com/fcm/send/ana", "keys": {"p256dh": "P", "auth": "A"}}


def utc(*a):
    return datetime(*a, tzinfo=UTC)


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(push, "send_push", lambda sub, payload, vapid: calls.append((sub["endpoint"], payload)))
    return calls


def subscribe(c, name="ana"):
    assert c.post("/api/push/subscribe", {**SUB, "endpoint": f"https://fcm.googleapis.com/fcm/send/{name}"}).status_code in (200, 204)


def run(env, now):
    return reminders.run_once(env[2] / "t.db", None, now)


# 10:00 UTC = 12:00 Ljubljana (CEST)
def setup_event(ana, **f):
    subscribe(ana)
    cid = make_cal(ana)
    eid = uid()
    assert not csync(ana, [ev(eid, cid, **f)])["rejected"]
    return cid, eid


def test_settings_api(ana):
    assert ana.get("/api/cal/reminders").json() == {
        "enabled": True, "lead_min": 10, "all_day_min": 540, "push": True, "email": False, "smtp": False}
    r = ana.put("/api/cal/reminders", {"lead_min": 30})
    assert r.json() == {
        "enabled": True, "lead_min": 30, "all_day_min": 540, "push": True, "email": False, "smtp": False}
    ana.put("/api/cal/reminders", {"enabled": False, "all_day_min": 480})
    assert ana.get("/api/cal/reminders").json() == {
        "enabled": False, "lead_min": 30, "all_day_min": 480, "push": True, "email": False, "smtp": False}
    for bad in ({"lead_min": -1}, {"lead_min": 99999}, {"all_day_min": 1440}):
        assert ana.put("/api/cal/reminders", bad).status_code == 422


def test_send_test(env, ana, sent):
    assert ana.post("/api/cal/reminders/test", {}).json() == {"devices": 0, "email": False}
    subscribe(ana)
    assert ana.post("/api/cal/reminders/test", {}).json() == {"devices": 1, "email": False}
    assert sent[0][1]["title"] == "Calendar reminders"


def test_default_lead_and_payload(env, ana, sent):
    cid, eid = setup_event(ana, location="Room 4")
    assert run(env, utc(2026, 5, 3, 9, 49)) == 0  # 11 min before
    assert run(env, utc(2026, 5, 3, 9, 51)) == 1
    (ep, p), = sent
    assert ep.endswith("/ana") and p["title"] == "Lunch"
    assert p["body"] == "In 9 min · 12:00–13:00 · Room 4"
    assert p["url"] == f"/calendar/#event={eid}&date=2026-05-03"


def test_dedupe_across_runs(env, ana, sent):
    setup_event(ana)
    assert run(env, utc(2026, 5, 3, 9, 52)) == 1
    assert run(env, utc(2026, 5, 3, 9, 53)) == 0
    assert len(sent) == 1


def test_stale_occurrence_skipped(env, ana, sent):
    setup_event(ana)
    assert run(env, utc(2026, 5, 3, 10, 6)) == 0  # more than 5 min after the start
    assert run(env, utc(2026, 5, 3, 10, 4)) == 1  # still within the grace


def test_override_precedence(env, ana, sent):
    cid, eid = setup_event(ana, reminder=60)
    ana.put("/api/cal/reminders", {"lead_min": 5})
    assert run(env, utc(2026, 5, 3, 8, 59)) == 0
    assert run(env, utc(2026, 5, 3, 9, 1)) == 1  # event says 60, not the default 5
    # none beats the default
    e2 = uid()
    csync(ana, [ev(e2, cid, reminder=-1, start="2026-05-04T10:00:00Z", end="2026-05-04T11:00:00Z")])
    assert run(env, utc(2026, 5, 4, 9, 58)) == 0
    # null falls back to the default
    e3 = uid()
    csync(ana, [ev(e3, cid, start="2026-05-05T10:00:00Z", end="2026-05-05T11:00:00Z")])
    assert run(env, utc(2026, 5, 5, 9, 56)) == 1


def test_disabled_and_muted(env, ana, sent):
    cid, eid = setup_event(ana)
    ana.put("/api/cal/reminders", {"enabled": False})
    assert run(env, utc(2026, 5, 3, 9, 55)) == 0
    ana.put("/api/cal/reminders", {"enabled": True})
    csync(ana, [{"entity": "cal_view", "id": cid, "ts": 2000, "fields": {"muted": True}}])
    assert next(c for c in csync(ana)["calendars"] if c["id"] == cid)["muted"] is True
    assert run(env, utc(2026, 5, 3, 9, 55)) == 0
    csync(ana, [{"entity": "cal_view", "id": cid, "ts": 3000, "fields": {"muted": False}}])
    assert run(env, utc(2026, 5, 3, 9, 55)) == 1


def test_no_subscription_not_marked(env, ana, sent):
    cid = make_cal(ana)
    csync(ana, [ev(uid(), cid)])
    assert run(env, utc(2026, 5, 3, 9, 55)) == 0
    subscribe(ana)
    assert run(env, utc(2026, 5, 3, 9, 56)) == 1


def test_shared_member_gets_own_settings_and_mute(env, ana, ben, sent):
    cid, eid = setup_event(ana)
    subscribe(ben, "ben")
    ana.post(f"/api/cal/calendars/{cid}/members", {"user_id": ben.user["id"]})
    ben.put("/api/cal/reminders", {"lead_min": 30})
    assert run(env, utc(2026, 5, 3, 9, 35)) == 1  # ben only (30 min), ana wants 10
    assert sent[0][0].endswith("/ben")
    assert run(env, utc(2026, 5, 3, 9, 52)) == 1
    assert sent[1][0].endswith("/ana")


def test_recurring_exdates_until(env, ana, sent):
    cid, eid = setup_event(ana, repeat="d:1", repeat_until="2026-05-06", exdates=["2026-05-04"])
    hits = []
    for day in (3, 4, 5, 6, 7):
        hits.append(run(env, utc(2026, 5, day, 9, 55)))
    assert hits == [1, 0, 1, 1, 0]
    assert sent[1][1]["url"].endswith("date=2026-05-05")


def test_overridden_occurrence_reminds_from_its_own_row(env, ana, sent):
    cid, eid = setup_event(ana, repeat="d:1")
    oid = uid()
    assert not csync(ana, [ev(oid, cid, ts=2000, title="Moved", start="2026-05-04T14:00:00Z",
                              end="2026-05-04T15:00:00Z", series_id=eid,
                              occurrence_start="2026-05-04T10:00:00Z")])["rejected"]
    assert run(env, utc(2026, 5, 4, 9, 55)) == 0
    assert run(env, utc(2026, 5, 4, 13, 55)) == 1 and sent[-1][1]["cal_event"] == oid
    assert run(env, utc(2026, 5, 5, 9, 55)) == 1 and sent[-1][1]["cal_event"] == eid


def test_recurring_weekly_and_monthly_clamp():
    d = date.fromisoformat
    assert reminders.is_occurrence("w:1", d("2026-05-03"), d("2026-05-10"))
    assert not reminders.is_occurrence("w:2", d("2026-05-03"), d("2026-05-10"))
    assert reminders.is_occurrence("w:1:mo,we", d("2026-05-04"), d("2026-05-06"))
    assert reminders.is_occurrence("m:1", d("2026-01-31"), d("2026-02-28"))
    assert not reminders.is_occurrence("m:1", d("2026-01-31"), d("2026-02-27"))
    assert reminders.is_occurrence("y:1", d("2024-02-29"), d("2026-02-28"))


def test_recurrence_follows_local_wall_time_across_dst(env, ana, sent):
    # 10:00 local in winter (09:00Z); in summer the same event is 08:00Z
    setup_event(ana, start="2026-03-20T09:00:00Z", end="2026-03-20T10:00:00Z", repeat="d:1", tz="Europe/Ljubljana")
    assert run(env, utc(2026, 4, 2, 7, 45)) == 0
    assert run(env, utc(2026, 4, 2, 7, 52)) == 1


def test_all_day_timing(env, ana, sent):
    cid, eid = setup_event(ana, all_day=True, start="2026-05-10", end="2026-05-11")
    assert run(env, utc(2026, 5, 10, 6, 59)) == 0  # 08:59 local, before 09:00
    assert run(env, utc(2026, 5, 10, 7, 1)) == 1
    assert sent[0][1]["body"] == "Today, all day"
    assert run(env, utc(2026, 5, 10, 7, 2)) == 0


def test_all_day_late_is_skipped_and_day_before_override(env, ana, sent):
    cid, eid = setup_event(ana, all_day=True, start="2026-05-10", end="2026-05-11")
    assert run(env, utc(2026, 5, 10, 12, 1)) == 0  # more than 3 h late
    e2 = uid()
    csync(ana, [ev(e2, cid, all_day=True, start="2026-05-20", end="2026-05-21", reminder=1440)])
    assert run(env, utc(2026, 5, 18, 8, 0)) == 0
    assert run(env, utc(2026, 5, 19, 7, 30)) == 1  # day before, 09:00 local
    assert sent[0][1]["body"] == "Tomorrow, all day"


def test_all_day_time_setting_and_todo_tz(env, ana, sent, monkeypatch):
    monkeypatch.setenv("TODO_TZ", "America/New_York")
    ana.put("/api/cal/reminders", {"all_day_min": 8 * 60})
    setup_event(ana, all_day=True, start="2026-05-10", end="2026-05-11")
    assert run(env, utc(2026, 5, 10, 11, 59)) == 0  # 07:59 EDT
    assert run(env, utc(2026, 5, 10, 12, 1)) == 1


def test_all_day_event_tz_beats_todo_tz(env, ana, sent):
    setup_event(ana, all_day=True, start="2026-05-10", end="2026-05-11", tz="Asia/Tokyo")
    assert run(env, utc(2026, 5, 10, 0, 1)) == 1  # 09:01 in Tokyo


def test_reminder_sync_roundtrip_and_validation(ana):
    cid, eid = setup_event(ana, reminder=15)
    assert get_ev(ana, eid)["reminder"] == 15
    csync(ana, [{"entity": "event", "id": eid, "ts": 2000, "fields": {"reminder": None}}])
    assert get_ev(ana, eid)["reminder"] is None
    r = csync(ana, [{"entity": "event", "id": eid, "ts": 3000, "fields": {"reminder": 10**9}}])
    assert r["rejected"]


def test_reminder_only_change_on_remote_event(env, ana, conn):
    cid = make_cal(ana)
    eid = uid()
    csync(ana, [ev(eid, cid)])
    conn.execute("UPDATE calendars SET kind = 'google' WHERE id = ?", (cid,))
    conn.execute("UPDATE events SET remote = 'r1', series_id = 's1', occurrence_start = dt_start WHERE id = ?", (eid,))
    conn.commit()
    r = csync(ana, [{"entity": "event", "id": eid, "ts": 5000, "fields": {"reminder": 5}}])
    assert not r["rejected"] and get_ev(ana, eid)["reminder"] == 5
    assert conn.execute("SELECT push FROM events WHERE id = ?", (eid,)).fetchone()[0] is None  # nothing queued
    r = csync(ana, [{"entity": "event", "id": eid, "ts": 6000, "fields": {"title": "x"}}])
    assert not r["rejected"]  # other fields of a remote occurrence are pushed (this occurrence only)
    assert conn.execute("SELECT push FROM events WHERE id = ?", (eid,)).fetchone()[0] == "update"


# --- email channel ---------------------------------------------------------------


@pytest.fixture
def mails(monkeypatch):
    from todo_server import mailer

    out = []
    monkeypatch.setattr(mailer, "send", lambda msg: out.append(msg))
    monkeypatch.setenv("TODO_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("TODO_PUBLIC_URL", "https://todo.example/")
    return out


def set_email(env, name="ana"):
    import sqlite3

    conn = sqlite3.connect(env[2] / "t.db")
    conn.execute("UPDATE users SET email = ? WHERE username = ?", (f"{name}@example.com", name))
    conn.commit()
    conn.close()


def test_email_sent_when_enabled(env, ana, sent, mails):
    set_email(env)
    ana.put("/api/cal/reminders", {"email": True})
    cid, eid = setup_event(ana, title="Dentist", location="Main St", start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z")
    assert run(env, utc(2026, 6, 1, 9, 55)) == 1
    assert len(sent) == 1 and len(mails) == 1
    m = mails[0]
    assert m["To"] == "ana@example.com" and m["Subject"] == "Dentist at 12:00"
    body = m.get_content()
    assert "Main St" in body and f"https://todo.example/calendar/#event={eid}&date=2026-06-01" in body


def test_email_off_by_default(env, ana, sent, mails):
    set_email(env)
    setup_event(ana, start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z")
    assert run(env, utc(2026, 6, 1, 9, 55)) == 1
    assert len(sent) == 1 and mails == []


def test_email_skipped_without_smtp(env, ana, sent, mails, monkeypatch):
    monkeypatch.delenv("TODO_SMTP_HOST")
    set_email(env)
    ana.put("/api/cal/reminders", {"email": True})
    assert ana.get("/api/cal/reminders").json()["smtp"] is False
    setup_event(ana, start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z")
    assert run(env, utc(2026, 6, 1, 9, 55)) == 1
    assert mails == [] and len(sent) == 1


def test_email_only_and_test_endpoint(env, ana, sent, mails):
    set_email(env)
    ana.put("/api/cal/reminders", {"email": True, "push": False})
    assert ana.get("/api/cal/reminders").json()["smtp"] is True
    assert ana.post("/api/cal/reminders/test", {}).json() == {"devices": 0, "email": True}
    assert len(mails) == 1
    setup_event(ana, start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z")
    assert run(env, utc(2026, 6, 1, 9, 55)) == 1
    assert sent == [] and len(mails) == 2


# --- per-event channel -----------------------------------------------------------


def test_channel_validation_and_roundtrip(ana):
    cid, eid = setup_event(ana, reminder=5, reminder_via="email")
    assert get_ev(ana, eid)["reminder_via"] == "email"
    csync(ana, [{"entity": "event", "id": eid, "ts": 2000, "fields": {"reminder_via": None}}])
    assert get_ev(ana, eid)["reminder_via"] is None
    assert csync(ana, [{"entity": "event", "id": eid, "ts": 3000, "fields": {"reminder_via": "sms"}}])["rejected"]


def test_channel_email_only_for_one_event(env, ana, sent, mails):
    set_email(env)  # account settings: push only
    setup_event(ana, title="Plain", start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z")
    csync(ana, [ev(uid(), make_cal(ana), title="Mail me", start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z",
                   reminder_via="email")])
    assert run(env, utc(2026, 6, 1, 9, 55)) == 2
    assert len(sent) == 1 and sent[0][1]["title"] == "Plain"
    assert len(mails) == 1 and mails[0]["Subject"].startswith("Mail me")


def test_channel_push_overrides_account_email_and_both(env, ana, sent, mails):
    set_email(env)
    ana.put("/api/cal/reminders", {"email": True, "push": False})
    cid, eid = setup_event(ana, title="P", start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z", reminder_via="push")
    csync(ana, [ev(uid(), cid, title="B", start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z", reminder_via="both")])
    assert run(env, utc(2026, 6, 1, 9, 55)) == 2
    assert sorted(p["title"] for _, p in sent) == ["B", "P"]
    assert len(mails) == 1 and mails[0]["Subject"].startswith("B")


def test_channel_email_without_address_not_marked(env, ana, sent, mails):
    setup_event(ana, start="2026-06-01T10:00:00Z", end="2026-06-01T11:00:00Z", reminder_via="email")
    assert run(env, utc(2026, 6, 1, 9, 55)) == 0
    assert sent == [] and mails == []


# --- push routing by app and snooze ------------------------------------------------


def subscribe_app(c, name, app):
    r = c.post("/api/push/subscribe", {**SUB, "endpoint": f"https://fcm.googleapis.com/fcm/send/{name}", "app": app})
    assert r.status_code in (200, 204)


def test_reminder_goes_to_calendar_subscription_only(env, ana, sent):
    subscribe_app(ana, "todo-sw", "todo")
    subscribe_app(ana, "cal-sw", "calendar")
    cid = make_cal(ana)
    assert not csync(ana, [ev(uid(), cid)])["rejected"]
    assert run(env, utc(2026, 5, 3, 9, 52)) == 1
    assert [ep for ep, _ in sent] == ["https://fcm.googleapis.com/fcm/send/cal-sw"]


def test_reminder_falls_back_to_all_without_calendar_subscription(env, ana, sent):
    subscribe_app(ana, "todo-sw", "todo")
    subscribe(ana, "old")  # untagged
    cid = make_cal(ana)
    assert not csync(ana, [ev(uid(), cid)])["rejected"]
    assert run(env, utc(2026, 5, 3, 9, 52)) == 1
    assert sorted(ep for ep, _ in sent) == ["https://fcm.googleapis.com/fcm/send/old", "https://fcm.googleapis.com/fcm/send/todo-sw"]


def test_subscribe_keeps_app_when_resent_without_it(env, ana):
    subscribe_app(ana, "x", "calendar")
    subscribe(ana, "x")
    row = env[1].execute("SELECT app FROM push_subs WHERE endpoint = 'https://fcm.googleapis.com/fcm/send/x'").fetchone()
    assert row[0] == "calendar"


def test_snooze_fires_again_once(env, ana, sent):
    cid, eid = setup_event(ana)
    assert run(env, utc(2026, 5, 3, 9, 52)) == 1
    occ = sent[0][1]["cal_occ"]
    assert occ == "2026-05-03T10:00:00Z"
    assert ana.post("/api/cal/reminders/snooze", {"event_id": eid, "occ": occ, "minutes": 10}).status_code == 200
    # snooze_until is relative to the wall clock; pin it to a fixed instant
    env[1].execute("UPDATE cal_reminders_sent SET snooze_until = ?", (int(utc(2026, 5, 3, 10, 12).timestamp() * 1000),))
    assert run(env, utc(2026, 5, 3, 10, 11)) == 0
    assert run(env, utc(2026, 5, 3, 10, 13)) == 1  # past the 5 min grace, still fires
    assert sent[1][1]["tag"] == sent[0][1]["tag"] and sent[1][1]["body"].startswith("Now")
    assert run(env, utc(2026, 5, 3, 10, 14)) == 0  # only once


def test_snooze_dropped_long_after_event_end(env, ana, sent):
    cid, eid = setup_event(ana)
    run(env, utc(2026, 5, 3, 9, 52))
    ana.post("/api/cal/reminders/snooze", {"event_id": eid, "occ": "2026-05-03T10:00:00Z", "minutes": 10})
    env[1].execute("UPDATE cal_reminders_sent SET snooze_until = 1")
    assert run(env, utc(2026, 5, 3, 12, 30)) == 0  # event ends 11:00 UTC (+1 h)
    assert len(sent) == 1


def test_snooze_validation(env, ana, sent):
    cid, eid = setup_event(ana)
    assert ana.post("/api/cal/reminders/snooze", {"event_id": eid, "occ": "2026-05-03T10:00:00Z"}).status_code == 404
    run(env, utc(2026, 5, 3, 9, 52))
    assert ana.post("/api/cal/reminders/snooze", {"event_id": eid, "occ": "2026-05-03T10:00:00Z", "minutes": 0}).status_code == 422
