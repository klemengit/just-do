"""Moving an event to a calendar of another account: copy first, delete the original only after the copy exists.

The client sends one create with `move_from: <old id>`. A local target exists at once, so the original goes at
once. A Google/CalDAV target has to be pushed first: `push._done` then deletes the original in the same transaction.
Fake providers come from test_cal_write (no real host is ever contacted).
"""

import json

import pytest
from test_cal_write import (  # noqa: F401  (net is a fixture)
    GCAL, WORK, _two_cals, connect_dav, connect_google, csync, edit, get_ev, net, new_event, now_ms, row,
    run_mirror, run_push,
)

from conftest import uid
from todo_server.cal import push


def local_cal(c, name="Home"):
    cid = uid()
    csync(c, [{"entity": "calendar", "id": cid, "ts": 1, "fields": {"name": name}}])
    return cid


def copy_of(src_id, cid, ts=None, **f):
    """The create the client sends for a move: a new event that replaces `src_id`."""
    return new_event(cid, ts or now_ms(), move_from=src_id, **f)


def second_account(conn, cids):
    """Make the WORK calendar belong to a second Google account (same fake server)."""
    src = conn.execute("SELECT * FROM cal_sources").fetchone()
    sid = uid()
    conn.execute("INSERT INTO cal_sources (id, user_id, kind, label, status, creds, remote_cals) VALUES (?,?,?,?,?,?,?)",
                 (sid, src["user_id"], "google", "other@example.com", "ok", src["creds"], "[]"))
    conn.execute("UPDATE calendars SET source_id = ? WHERE id = ?", (sid, cids[WORK]))


def live(c):
    return [e for e in csync(c)["events"] if not e["deleted"]]


def test_local_to_google(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    home = local_cal(ana)
    src = new_event(home, title="Lunch", notes="n", location="Cafe", reminder=15)
    csync(ana, [src])
    cp = copy_of(src["id"], cids[GCAL], title="Lunch", notes="n", location="Cafe", reminder=15)
    assert csync(ana, [cp])["rejected"] == []
    assert row(conn, src["id"])["deleted"] == 0  # not yet: the copy is not at Google
    assert row(conn, cp["id"])["move_from"] == src["id"] and row(conn, cp["id"])["push"] == "create"
    assert get_ev(ana, cp["id"])["move_from"] == src["id"]
    run_push(env, net)
    assert [e["summary"] for e in net.google.events.values()] == ["Lunch"]
    assert row(conn, src["id"])["deleted"] == 1 and row(conn, src["id"])["push"] is None
    r = row(conn, cp["id"])
    assert r["move_from"] is None and r["push"] is None and r["reminder"] == 15
    assert get_ev(ana, cp["id"])["move_from"] is None and get_ev(ana, src["id"])["deleted"]
    assert [e["id"] for e in live(ana)] == [cp["id"]]


def test_local_to_caldav(ana, net, env, conn):
    _, dcid = connect_dav(ana)
    home = local_cal(ana)
    src = new_event(home, title="Call")
    csync(ana, [src])
    cp = copy_of(src["id"], dcid, title="Call")
    assert csync(ana, [cp])["rejected"] == []
    assert row(conn, src["id"])["deleted"] == 0
    run_push(env, net)
    assert [net.dav.summary(p) for p in net.dav.objects] == ["Call"]
    assert row(conn, src["id"])["deleted"] == 1 and row(conn, cp["id"])["move_from"] is None


def test_google_to_local_is_at_once_and_deletes_at_google(ana, net, env, conn):
    s, cids = connect_google(ana, net)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, s["id"])
    eid = f"{cids[GCAL]}:e1"
    home = local_cal(ana)
    cp = copy_of(eid, home, title="Plan")
    assert csync(ana, [cp])["rejected"] == []
    assert row(conn, eid)["deleted"] == 1 and row(conn, eid)["push"] == "delete"
    assert row(conn, cp["id"])["move_from"] is None  # a local copy is done at once
    run_push(env, net)
    assert net.google.events["e1"]["status"] == "cancelled"
    assert net.google.send_updates == ["none"]  # deleting never mails guests
    run_mirror(env, net, s["id"])
    assert [e["id"] for e in live(ana)] == [cp["id"]]


def test_caldav_to_google(ana, net, env, conn):
    gs, cids = connect_google(ana, net)
    ds, dcid = connect_dav(ana)
    net.dav.store("/cal/home/work/x1.ics", "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\nBEGIN:VEVENT\r\nUID:x1\r\n"
                  "DTSTAMP:20260101T000000Z\r\nDTSTART;VALUE=DATE:20270105\r\nDTEND;VALUE=DATE:20270106\r\nSUMMARY:Dav\r\n"
                  "END:VEVENT\r\nEND:VCALENDAR\r\n")
    run_mirror(env, net, ds["id"])
    src = next(e for e in live(ana) if e["calendar_id"] == dcid)
    cp = copy_of(src["id"], cids[GCAL], title="Dav", start=src["start"], end=src["end"])
    assert csync(ana, [cp])["rejected"] == []
    run_push(env, net)  # the copy is created and the delete of the original queued ...
    assert [e["summary"] for e in net.google.events.values()] == ["Dav"] and net.dav.objects
    run_push(env, net)  # ... and sent in the next round
    assert net.dav.objects == {}  # the original is gone at the CalDAV server
    assert row(conn, src["id"])["deleted"] == 1


def test_google_account_to_other_account(ana, net, env, conn):
    s, cids = _two_cals(ana, net, env)
    second_account(conn, cids)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, s["id"])
    eid = f"{cids[GCAL]}:e1"
    # a plain calendar_id change between the accounts is still refused ...
    assert "accounts" in csync(ana, [edit(eid, now_ms(), calendar_id=cids[WORK])])["rejected"][0]["reason"]
    # ... a copy with move_from is the way
    cp = copy_of(eid, cids[WORK], title="Plan")
    assert csync(ana, [cp])["rejected"] == []
    run_push(env, net)
    assert [e["summary"] for e in net.google.work.values()] == ["Plan"] and net.google.events["e1"]["status"] == "confirmed"
    run_push(env, net)
    assert net.google.events["e1"]["status"] == "cancelled"
    assert row(conn, eid)["deleted"] == 1 and row(conn, cp["id"])["move_from"] is None


def test_failed_create_keeps_the_original(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    home = local_cal(ana)
    src = new_event(home, title="Lunch")
    csync(ana, [src])
    cp = copy_of(src["id"], cids[GCAL], title="Lunch")
    csync(ana, [cp])
    net.google.fail["POST"] = (400, '{"error": {"message": "Bad request"}}')
    run_push(env, net)
    assert row(conn, src["id"])["deleted"] == 0
    err = get_ev(ana, cp["id"])
    assert err["sync_error"] and "original is kept" in err["sync_error"] and err["move_from"] == src["id"]
    assert not get_ev(ana, src["id"])["deleted"]
    csync(ana, [edit(cp["id"], now_ms(5), title="Lunch 2")])  # a new change retries; the move finishes then
    run_push(env, net)
    assert row(conn, src["id"])["deleted"] == 1 and get_ev(ana, cp["id"])["sync_error"] is None
    assert [e["summary"] for e in net.google.events.values()] == ["Lunch 2"]


def test_transient_failure_retries_and_keeps_the_original_meanwhile(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    home = local_cal(ana)
    src = new_event(home)
    csync(ana, [src])
    cp = copy_of(src["id"], cids[GCAL])
    csync(ana, [cp])
    net.google.fail["POST"] = (503, "")
    run_push(env, net)
    assert row(conn, src["id"])["deleted"] == 0 and row(conn, cp["id"])["push_tries"] == 1
    conn.execute("UPDATE events SET push_next = 0")
    run_push(env, net)
    assert row(conn, src["id"])["deleted"] == 1


def test_crash_between_create_and_delete_does_not_duplicate(ana, net, env, conn, monkeypatch):
    _, cids = connect_google(ana, net)
    home = local_cal(ana)
    src = new_event(home, title="Lunch")
    csync(ana, [src])
    cp = copy_of(src["id"], cids[GCAL], title="Lunch")
    csync(ana, [cp])
    real = push._done
    calls = []

    def crash(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("process died after the provider reply")
        return real(*a, **k)

    monkeypatch.setattr(push, "_done", crash)
    run_push(env, net)  # the event is at Google, but we did not record it
    assert len(net.google.events) == 1 and row(conn, src["id"])["deleted"] == 0
    conn.execute("UPDATE events SET push_next = 0")
    run_push(env, net)  # create again: Google says 409, we patch the same event
    assert len(net.google.events) == 1
    assert row(conn, src["id"])["deleted"] == 1 and row(conn, cp["id"])["move_from"] is None
    run_push(env, net)  # nothing left to do
    assert len(net.google.events) == 1


def test_original_delete_that_fails_is_retried_without_a_second_copy(ana, net, env, conn):
    gs, cids = connect_google(ana, net)
    ds, dcid = connect_dav(ana)
    net.google.put("e1", "Plan", 3)
    run_mirror(env, net, gs["id"])
    eid = f"{cids[GCAL]}:e1"
    cp = copy_of(eid, dcid, title="Plan")
    csync(ana, [cp])
    net.google.fail["DELETE"] = (503, "")
    run_push(env, net)  # the DAV copy is made, then the delete of the Google original fails
    run_push(env, net)
    assert len(net.dav.objects) == 1 and row(conn, eid)["push"] == "delete" and row(conn, cp["id"])["move_from"] is None
    conn.execute("UPDATE events SET push_next = 0")
    run_push(env, net)
    assert net.google.events["e1"]["status"] == "cancelled" and len(net.dav.objects) == 1


def test_same_create_sent_again_is_harmless(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    home = local_cal(ana)
    src = new_event(home)
    csync(ana, [src])
    cp = copy_of(src["id"], cids[GCAL])
    csync(ana, [cp])
    run_push(env, net)
    assert csync(ana, [cp])["rejected"] == []  # an outbox retry after the sync reply was lost
    run_push(env, net)
    assert len(net.google.events) == 1 and row(conn, src["id"])["deleted"] == 1
    assert len([e for e in live(ana)]) == 1


def test_deleting_the_copy_before_the_push_cancels_the_move(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    home = local_cal(ana)
    src = new_event(home)
    csync(ana, [src])
    cp = copy_of(src["id"], cids[GCAL])
    csync(ana, [cp])
    csync(ana, [edit(cp["id"], now_ms(1), deleted=True)])
    run_push(env, net)
    assert net.google.events == {} and row(conn, src["id"])["deleted"] == 0


def test_rejections(ana, ben, net, env, conn):
    s, cids = connect_google(ana, net)
    home = local_cal(ana)
    reason = lambda ch: csync(ana, [ch])["rejected"][0]["reason"]  # noqa: E731

    guests = new_event(home, attendees=[{"email": "x@example.com", "name": "X", "status": "accepted"}])
    csync(ana, [guests])
    assert "guests" in reason(copy_of(guests["id"], cids[GCAL]))

    series = new_event(home, repeat="d:1")
    csync(ana, [series])
    assert "repeating" in reason(copy_of(series["id"], cids[GCAL]))
    single = new_event(home)
    csync(ana, [single])
    assert "repeating" in reason(copy_of(single["id"], local_cal(ana, "Work"), repeat="d:1"))  # a repeating copy

    net.google.put("s1", "Daily", 1, recurrence=["RRULE:FREQ=DAILY;COUNT=5"])
    net.google.put("s1_1", "Daily", 1, recurringEventId="s1", originalStartTime={"date": net.google.events["s1"]["start"]["date"]})
    net.google.put("g2", "Guests", 4, attendees=[{"email": "x@example.com", "responseStatus": "accepted"}])
    run_mirror(env, net, s["id"])
    occ = next(e for e in live(ana) if e["title"] == "Daily")
    assert "repeating" in reason(copy_of(occ["id"], home))
    g2 = next(e for e in live(ana) if e["title"] == "Guests")
    assert "guests" in reason(copy_of(g2["id"], home))
    assert row(conn, g2["id"])["deleted"] == 0

    plain = new_event(home)
    csync(ana, [plain])
    assert "not writable" in reason(copy_of(plain["id"], cids["hol"]))  # target without write permission
    holiday = uid()
    conn.execute("INSERT INTO events (id, calendar_id, title, dt_start, dt_end, rev) VALUES (?,?,?,?,?,1)",
                 (holiday, cids["hol"], "Holiday", "2027-01-01", "2027-01-02"))
    assert "not writable" in reason(copy_of(holiday, home))  # original in a read-only calendar
    assert "not a member" in csync(ben, [copy_of(plain["id"], local_cal(ben))])["rejected"][0]["reason"]  # not ben's event
    assert "invalid value for move_from" in reason(copy_of(uid(), cids[GCAL]))  # no such event
    assert "invalid value for move_from" in reason(copy_of(plain["id"], home))  # same calendar

    # already being moved
    first = copy_of(plain["id"], cids[GCAL])
    assert csync(ana, [first])["rejected"] == []
    assert "already being moved" in reason(copy_of(plain["id"], cids[GCAL]))
    # nothing was changed by the rejected ones
    assert row(conn, plain["id"])["deleted"] == 0 and row(conn, series["id"])["deleted"] == 0


def test_original_deleted_before_the_copy_cannot_be_moved(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    home = local_cal(ana)
    src = new_event(home)
    csync(ana, [src])
    csync(ana, [edit(src["id"], now_ms(), deleted=True)])
    assert "move_from" in csync(ana, [copy_of(src["id"], cids[GCAL])])["rejected"][0]["reason"]
    assert net.google.events == {}


def test_old_clients_and_plain_creates_are_unchanged(ana, net, env, conn):
    _, cids = connect_google(ana, net)
    ch = new_event(cids[GCAL], title="Plain")
    assert csync(ana, [ch])["rejected"] == []
    run_push(env, net)
    assert row(conn, ch["id"])["move_from"] is None and len(net.google.events) == 1
    assert json.dumps(get_ev(ana, ch["id"]))  # move_from is null in the JSON
