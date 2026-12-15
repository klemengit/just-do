from datetime import date

import pytest
from conftest import make_item, make_list

from todo_server.repeat import next_occurrence, validate

TODAY = date(2026, 11, 16)


@pytest.mark.parametrize(
    "rule,due,remind,today,exp",
    [
        ("d:1", "2026-11-16", None, TODAY, ("2026-11-17", None)),
        ("d:3", "2026-11-10", None, TODAY, ("2026-11-19", None)),
        ("w:1:mo", "2026-11-16", None, TODAY, ("2026-11-23", None)),
        ("w:1:mo,th", "2026-11-16", None, TODAY, ("2026-11-19", None)),
        ("w:2:mo,th", "2026-11-19", None, TODAY, ("2026-11-30", None)),
        ("w:2:mo", "2026-11-16", None, TODAY, ("2026-11-30", None)),
        ("w:1", "2026-11-12", None, TODAY, ("2026-11-19", None)),
        ("m:1:31", "2026-10-31", None, TODAY, ("2026-11-30", None)),
        ("m:1:31", "2026-11-30", None, TODAY, ("2026-12-31", None)),
        ("y:1", "2024-02-29", None, TODAY, ("2027-02-28", None)),
        ("d:1", None, None, TODAY, ("2026-11-17", None)),
        ("d:1", "2026-11-16", "2026-11-16T07:00:00Z", TODAY, ("2026-11-17", "2026-11-17T07:00:00Z")),
        ("d:1", "2026-03-28", "2026-03-28T07:00:00Z", date(2026, 3, 28), ("2026-03-29", "2026-03-29T06:00:00Z")),
        ("d:1", None, "2026-11-16T07:00:00Z", TODAY, ("2026-11-17", "2026-11-17T07:00:00Z")),
    ],
)
def test_next_occurrence(rule, due, remind, today, exp):
    assert next_occurrence(rule, due, remind, today) == exp


@pytest.mark.parametrize("rule", ["d:1", "w:2:mo,th", "m:1", "m:3:31", "y:365"])
def test_valid(rule):
    assert validate(rule) == rule


@pytest.mark.parametrize(
    "rule", ["", "x:1", "d:0", "d:366", "d:1:mo", "w:1:xx", "m:1:32", "m:1:0", "y:1:3", "d", "d:-1", "w:1:mo,", 5]
)
def test_invalid(rule):
    with pytest.raises(ValueError):
        validate(rule)


def test_patch_done_advances(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "water", due="2020-01-01", remind_at="2020-01-01T07:00:00Z", repeat="d:1")
    r = ana.patch(f"/api/items/{iid}", {"done": True})
    assert r.status_code == 200
    it = r.json()
    assert it["done"] is False and it["done_at"] is None and it["repeat"] == "d:1"
    assert it["due"] > "2020-01-01" and it["remind_at"].startswith(it["due"][:4])
    assert it["remind_at"] > "2020-01-01T07:00:00Z"


def test_patch_done_without_repeat_unchanged(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "plain", due="2020-01-01")
    it = ana.patch(f"/api/items/{iid}", {"done": True}).json()
    assert it["done"] is True and it["due"] == "2020-01-01"


def test_repeat_set_and_clear(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "x")
    assert ana.patch(f"/api/items/{iid}", {"repeat": "w:1:mo,th"}).json()["repeat"] == "w:1:mo,th"
    assert ana.patch(f"/api/items/{iid}", {"repeat": "bogus"}).status_code == 422
    assert ana.patch(f"/api/items/{iid}", {"repeat": None}).json()["repeat"] is None


def test_post_item_repeat(ana):
    lid = make_list(ana)
    r = ana.post("/api/items", {"id": "00000000-0000-0000-0000-000000000001", "list_id": lid, "text": "t", "repeat": "m:1"})
    assert r.status_code == 200 and r.json()["repeat"] == "m:1"


def test_sync_carries_repeat(ana, ben):
    lid = make_list(ana)
    iid = make_item(ana, lid, "x", repeat="y:1")
    items = {i["id"]: i for i in ana.sync()["items"]}
    assert items[iid]["repeat"] == "y:1"
    res = ana.sync([{"entity": "item", "id": iid, "ts": 5000, "fields": {"repeat": "zzz"}}])
    assert res["rejected"] and res["rejected"][0]["id"] == iid
