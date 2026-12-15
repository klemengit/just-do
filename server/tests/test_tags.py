"""Item tags: normalisation, last-writer-wins sync, REST."""

import pytest
from conftest import make_item, make_list, uid

from todo_server.sync import normalize_tags


def test_normalize():
    assert normalize_tags(["#Meal", "meal", " ", "#", "ŠČŽ", "x" * 40]) == ["meal", "ščž", "x" * 30]
    assert normalize_tags([]) is None
    assert normalize_tags(None) is None
    with pytest.raises(ValueError):
        normalize_tags("meal")
    with pytest.raises(ValueError):
        normalize_tags([1])


def change(iid, ts, tags):
    return {"entity": "item", "id": iid, "ts": ts, "fields": {"tags": tags}}


def tags_of(client, iid):
    return next(i for i in client.sync()["items"] if i["id"] == iid)["tags"]


def test_sync_roundtrip_and_lww(ana, ben):
    lid = make_list(ana)
    assert ana.post(f"/api/lists/{lid}/members", {"username": "ben"}).status_code == 200
    iid = make_item(ana, lid, "carrots", ts=1000, tags=["#MealPrep", "veg"])
    assert tags_of(ben, iid) == ["mealprep", "veg"]
    ana.sync([change(iid, 3000, ["new"])])
    ben.sync([change(iid, 2000, ["old"])])  # older write loses
    assert tags_of(ana, iid) == ["new"]
    ben.sync([change(iid, 4000, None)])  # newer clear wins
    assert tags_of(ana, iid) is None


def test_sync_rejects_bad_tags(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    r = ana.sync([change(iid, 2000, "x")])
    assert r["rejected"] and "tags" in r["rejected"][0]["reason"]


def test_rest_add_and_patch(ana):
    lid = make_list(ana)
    r = ana.post("/api/items", {"id": uid(), "list_id": lid, "text": "a", "tags": ["#Veg", "veg"]})
    assert r.json()["tags"] == ["veg"]
    iid = r.json()["id"]
    assert ana.patch(f"/api/items/{iid}", {"tags": ["b", "c"]}).json()["tags"] == ["b", "c"]
    assert ana.patch(f"/api/items/{iid}", {"done": True}).json()["tags"] == ["b", "c"]
    assert ana.patch(f"/api/items/{iid}", {"tags": []}).json()["tags"] is None
    assert ana.patch(f"/api/items/{iid}", {"tags": "x"}).status_code == 422
    assert ana.get(f"/api/lists/{lid}/items").json()[0]["tags"] is None
