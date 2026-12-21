"""GTD contexts (places): a per-user list, and an item field that does not follow the project."""

from conftest import make_item, make_list

OFFICE = {"key": "office", "name": "Office"}
RATECE = {"key": "ratece", "name": "Rateče"}


def test_contexts_default_empty(ana):
    assert ana.get("/api/me").json()["contexts"] == []
    assert ana.sync()["contexts"] == []


def test_contexts_set_sync_utf8_per_user(ana, ben):
    mine = [OFFICE, RATECE, {"key": "home", "name": "Home"}]
    r = ana.patch("/api/me", {"contexts": mine})
    assert r.status_code == 200, r.text
    assert r.json()["contexts"] == mine
    assert ana.sync()["contexts"] == mine
    assert ben.get("/api/me").json()["contexts"] == []
    assert ana.patch("/api/me", {"focus_limit": 3}).json()["contexts"] == mine  # other settings keep them
    assert ana.patch("/api/me", {"areas": []}).json()["contexts"] == mine  # areas are separate
    assert ana.patch("/api/me", {"contexts": []}).json()["contexts"] == []
    ana.patch("/api/me", {"contexts": mine})
    assert ana.patch("/api/me", {"contexts": None}).json()["contexts"] == []


def test_contexts_invalid(ana):
    for bad in ([{"key": "", "name": "x"}], [{"key": "a", "name": ""}], [OFFICE, {"key": "OFFICE", "name": "Again"}],
                [{"key": "k%d" % n, "name": "n"} for n in range(21)]):
        assert ana.patch("/api/me", {"contexts": bad}).status_code == 422, bad


def test_item_context_field_sync_and_filter(ana):
    lid = make_list(ana)
    a = make_item(ana, lid, "at office", context="office")
    b = make_item(ana, lid, "anywhere")
    c = make_item(ana, lid, "at home", context="home")
    items = {i["id"]: i for i in ana.get(f"/api/lists/{lid}/items").json()}
    assert (items[a]["context"], items[b]["context"], items[c]["context"]) == ("office", None, "home")
    assert ana.sync()["items"] and {i["id"]: i["context"] for i in ana.sync()["items"]}[a] == "office"
    only = lambda q: [i["text"] for i in ana.get(f"/api/lists/{lid}/items{q}").json()]  # noqa: E731
    assert only("?context=office") == ["at office"]
    assert only("?context=") == ["anywhere"]
    assert len(only("")) == 3
    # change and clear it through the REST patch
    assert ana.patch(f"/api/items/{b}", {"context": "home"}).json()["context"] == "home"
    assert ana.patch(f"/api/items/{b}", {"context": None}).json()["context"] is None


def test_removing_a_context_leaves_the_key(ana):
    ana.patch("/api/me", {"contexts": [OFFICE]})
    lid = make_list(ana)
    a = make_item(ana, lid, "x", context="office")
    ana.patch("/api/me", {"contexts": []})
    assert ana.get(f"/api/lists/{lid}/items").json()[0]["context"] == "office"


def test_step_context_is_its_own(ana):
    lid = make_list(ana)
    p = make_item(ana, lid, "proj", kind="project", context="office")
    s = make_item(ana, lid, "step", parent_id=p)
    got = {i["id"]: i for i in ana.get(f"/api/lists/{lid}/items").json()}
    assert got[p]["context"] == "office" and got[s]["context"] is None
