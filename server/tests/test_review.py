"""Weekly review: per-user settings and the `touched_at` / `woke_at` item fields."""

from conftest import make_item, make_list
from todo_server import push

KEYS = ("review_enabled", "review_day", "review_time", "last_review_at", "review_snoozed_until")


def item_of(c, iid):
    return next(i for i in c.sync()["items"] if i["id"] == iid)


def test_review_defaults(ana):
    me = ana.get("/api/me").json()
    assert (me["review_enabled"], me["review_day"], me["review_time"]) == (True, 5, "14:00")
    assert me["last_review_at"] is None and me["review_snoozed_until"] is None
    assert ana.sync()["review"] == {k: me[k] for k in KEYS}


def test_review_settings_round_trip(ana, ben):
    r = ana.patch("/api/me", {"review_enabled": False, "review_day": 0, "review_time": "08:30",
                              "last_review_at": 1234, "review_snoozed_until": 5678}).json()
    assert (r["review_enabled"], r["review_day"], r["review_time"], r["last_review_at"], r["review_snoozed_until"]) \
        == (False, 0, "08:30", 1234, 5678)
    assert ana.get("/api/me").json()["review_time"] == "08:30"
    assert ana.sync()["review"]["review_snoozed_until"] == 5678  # every device hears it with the next sync
    assert ben.sync()["review"]["review_enabled"] is True  # per user
    # a partial patch leaves the rest, null clears the two times
    r = ana.patch("/api/me", {"review_snoozed_until": None}).json()
    assert r["review_snoozed_until"] is None and r["last_review_at"] == 1234 and r["review_day"] == 0
    # other settings do not touch the review ones
    ana.patch("/api/me", {"focus_limit": 3})
    assert ana.get("/api/me").json()["review_time"] == "08:30"


def test_review_settings_validation(ana):
    for body in ({"review_day": 7}, {"review_day": -1}, {"review_day": None}, {"review_time": "25:00"},
                 {"review_time": "9:00"}, {"review_time": None}, {"review_enabled": None}, {"review_enabled": 1},
                 {"last_review_at": -5}, {"last_review_at": "x"}):
        assert ana.patch("/api/me", body).status_code == 422, body
    assert ana.get("/api/me").json()["review_day"] == 5


def test_touched_at_follows_edits_not_reordering(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "task")
    t0 = item_of(ana, iid)["touched_at"]
    assert t0 >= item_of(ana, iid)["created_at"]
    ana.sync([{"entity": "item", "id": iid, "ts": t0 + 5000, "fields": {"position": 99}}])
    assert item_of(ana, iid)["touched_at"] == t0  # moving it in the list is not a touch
    ana.sync([{"entity": "item", "id": iid, "ts": t0 + 7000, "fields": {"notes": "n"}}])
    assert item_of(ana, iid)["touched_at"] == t0 + 7000
    ana.sync([{"entity": "item", "id": iid, "ts": t0 + 6000, "fields": {"text": "older"}}])
    assert item_of(ana, iid)["touched_at"] == t0 + 7000  # never goes back
    ana.sync([{"entity": "item", "id": iid, "ts": t0 + 9000, "fields": {"state": "waiting"}}])
    assert item_of(ana, iid)["touched_at"] == t0 + 9000


def test_woke_at_marks_woken_tasks(ana, tmp_path, env):
    lid = make_list(ana)
    iid = make_item(ana, lid, "task")
    ana.sync([{"entity": "item", "id": iid, "ts": 2000, "fields": {"state": "later", "state_date": "2026-12-10"}}])
    assert item_of(ana, iid)["woke_at"] is None
    push.wake_later_once(tmp_path / "t.db", "2026-12-10")
    it = item_of(ana, iid)
    assert it["state"] == "normal" and it["woke_at"] is not None
    assert it["touched_at"] >= it["woke_at"]
    # an ordinary "back to normal" is not a wake-up
    other = make_item(ana, lid, "other", state="later")
    ana.sync([{"entity": "item", "id": other, "ts": 3000, "fields": {"state": "normal", "state_date": None}}])
    assert item_of(ana, other)["woke_at"] is None
