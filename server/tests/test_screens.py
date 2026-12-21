"""The optional Focus and Today screens: per-user settings, off until set."""

from conftest import make_item, make_list


def test_screens_default_off(ana):
    me = ana.get("/api/me").json()
    assert me["focus_on"] is False and me["today_on"] is False
    assert ana.sync()["screens"] == {"focus_on": False, "today_on": False, "style": "gtd"}


def test_screens_set_and_sync(ana, ben):
    r = ana.patch("/api/me", {"focus_on": True})
    assert r.status_code == 200, r.text
    assert (r.json()["focus_on"], r.json()["today_on"]) == (True, False)
    assert ana.patch("/api/me", {"today_on": True}).json()["focus_on"] is True  # the other one is kept
    assert ana.sync()["screens"] == {"focus_on": True, "today_on": True, "style": "gtd"}
    assert ben.get("/api/me").json()["focus_on"] is False  # per user
    assert ana.patch("/api/me", {"focus_on": False, "today_on": False}).json()["today_on"] is False
    assert ana.patch("/api/me", {"focus_limit": 3}).json()["focus_on"] is False  # other settings leave them


def test_screens_invalid(ana):
    for body in ({"focus_on": None}, {"today_on": "yes"}, {"focus_on": 1}):
        assert ana.patch("/api/me", body).status_code == 422, body


def test_focus_still_stored_when_off(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    r = ana.sync([{"entity": "focus", "id": iid, "ts": 2000, "fields": {"on": True}}], since=0)
    assert r["focus"] and r["focus"][0]["on"] is True
    assert ana.get(f"/api/lists/{lid}/items").json()[0]["focus"] is True


def test_style_default_set_sync_invalid(ana, ben):
    assert ana.get("/api/me").json()["style"] == "gtd"
    r = ana.patch("/api/me", {"style": "simple"})
    assert r.status_code == 200, r.text
    assert r.json()["style"] == "simple"
    assert ana.sync()["screens"]["style"] == "simple"
    assert ana.patch("/api/me", {"focus_on": True}).json()["style"] == "simple"  # other settings keep it
    assert ben.get("/api/me").json()["style"] == "gtd"  # per user
    for bad in ("fancy", None, 1):
        assert ana.patch("/api/me", {"style": bad}).status_code == 422, bad
    assert ana.patch("/api/me", {"style": "gtd"}).json()["style"] == "gtd"
