"""The areas user setting (Work and Personal until the user edits them)."""

from todo_server import live

DEFAULTS = [{"key": "work", "name": "Work"}, {"key": "personal", "name": "Personal"}]


def test_areas_default(ana):
    assert ana.get("/api/me").json()["areas"] == DEFAULTS
    assert ana.sync()["areas"] == DEFAULTS


def test_areas_set_rename_remove(ana):
    mine = [{"key": "work", "name": "Lab"}, {"key": "home", "name": "Home"}, {"key": "personal", "name": "Personal"}]
    r = ana.patch("/api/me", {"areas": mine})
    assert r.status_code == 200, r.text
    assert r.json()["areas"] == mine
    assert ana.get("/api/me").json()["areas"] == mine
    assert ana.sync()["areas"] == mine
    # Removing an area is just a shorter list; an empty list is allowed (no areas, no switch).
    assert ana.patch("/api/me", {"areas": mine[:1]}).json()["areas"] == mine[:1]
    assert ana.patch("/api/me", {"areas": []}).json()["areas"] == []
    assert ana.sync()["areas"] == []
    # null goes back to the defaults; leaving the key out keeps the areas.
    assert ana.patch("/api/me", {"areas": None}).json()["areas"] == DEFAULTS
    ana.patch("/api/me", {"areas": mine})
    assert ana.patch("/api/me", {"focus_limit": 3}).json()["areas"] == mine


def test_areas_are_per_user(ana, ben):
    ana.patch("/api/me", {"areas": [{"key": "k", "name": "Clients"}]})
    assert ben.get("/api/me").json()["areas"] == DEFAULTS


def test_areas_names_trimmed(ana):
    r = ana.patch("/api/me", {"areas": [{"key": " lab ", "name": "  My   lab "}]})
    assert r.json()["areas"] == [{"key": "lab", "name": "My lab"}]


def test_areas_invalid(ana):
    bad = [
        [{"key": "", "name": "X"}],
        [{"key": "x", "name": "  "}],
        [{"key": "x" * 41, "name": "X"}],
        [{"key": "x", "name": "N" * 41}],
        [{"key": "a", "name": "A"}, {"key": "A", "name": "B"}],
        [{"key": f"k{n}", "name": f"N{n}"} for n in range(21)],
        [{"key": 1, "name": "X"}],
        [{"name": "X"}],
        "Work",
    ]
    for areas in bad:
        assert ana.patch("/api/me", {"areas": areas}).status_code == 422, areas
    assert ana.get("/api/me").json()["areas"] == DEFAULTS


def test_areas_change_wakes_other_devices(ana, monkeypatch):
    woke = []
    monkeypatch.setattr(live, "notify", lambda uids: woke.append(list(uids)))
    ana.patch("/api/me", {"areas": [{"key": "work", "name": "Work"}]})
    assert woke == [[ana.user["id"]]]
