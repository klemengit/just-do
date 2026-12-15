"""REST wrappers (agent API): they must behave like a sync push."""

from conftest import make_item, make_list, uid


def share(owner, lid, name):
    assert owner.post(f"/api/lists/{lid}/members", {"username": name}).status_code == 200


def test_list_items_filter(ana):
    lid = make_list(ana)
    a = make_item(ana, lid, "open")
    b = make_item(ana, lid, "closed")
    ana.patch(f"/api/items/{b}", {"done": True})
    ana.delete(f"/api/items/{make_item(ana, lid, 'gone')}")

    def ids(q):
        return {i["id"] for i in ana.get(f"/api/lists/{lid}/items{q}").json()}

    assert ids("") == {a, b}
    assert ids("?done=false") == {a}
    assert ids("?done=true") == {b}
    assert ids("?done=all") == {a, b}
    assert ana.get(f"/api/lists/{lid}/items?done=x").status_code == 422


def test_list_items_membership(ana, ben):
    lid = make_list(ana)
    assert ben.get(f"/api/lists/{lid}/items").status_code == 403
    assert ben.get(f"/api/lists/{uid()}/items").status_code == 404


def test_create_list_appears_in_sync(ana, ben):
    r = ana.post("/api/lists", {"name": "Garden", "kind": "tasks"})
    assert r.status_code == 200
    lst = r.json()
    assert lst["name"] == "Garden" and lst["members"] == [ana.user["id"]] and not lst["deleted"]
    assert lst["position"] > 0
    pulled = ana.sync()
    assert lst["id"] in pulled["list_ids"]
    assert any(x["id"] == lst["id"] for x in pulled["lists"])
    assert not any(x["id"] == lst["id"] for x in ben.sync()["lists"])


def test_create_list_validation(ana):
    assert ana.post("/api/lists", {"name": "x", "kind": "bogus"}).status_code == 422
    assert ana.post("/api/lists", {"name": "  ", "kind": "tasks"}).status_code == 422


def test_patch_item_reaches_other_user(ana, ben):
    lid = make_list(ana)
    share(ana, lid, "ben")
    iid = make_item(ana, lid, "milk")
    cursor = ben.sync()["cursor"]
    r = ana.patch(
        f"/api/items/{iid}",
        {"text": "oat milk", "store": "Hofer", "due": "2030-01-02", "notes": "2l",
         "remind": "2030-01-02T08:00:00+01:00", "done": True},
    )
    assert r.status_code == 200
    got = r.json()
    assert got["text"] == "oat milk" and got["store"] == "Hofer" and got["done"] is True
    assert got["done_at"] and got["due"] == "2030-01-02" and got["remind_at"] == "2030-01-02T07:00:00Z"
    pulled = next(i for i in ben.sync(since=cursor)["items"] if i["id"] == iid)
    assert pulled == got
    assert ana.patch(f"/api/items/{iid}", {"store": None, "done": False}).json()["store"] is None
    assert ana.get(f"/api/lists/{lid}/items?done=false").json()[0]["done_at"] is None


def test_patch_beats_future_sync_timestamp(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "milk", ts=4_000_000_000_000)
    assert ana.patch(f"/api/items/{iid}", {"text": "bread"}).json()["text"] == "bread"


def test_patch_keeps_other_fields(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "milk", store="Lidl")
    got = ana.patch(f"/api/items/{iid}", {"done": True}).json()
    assert got["store"] == "Lidl" and got["text"] == "milk"


def test_patch_item_non_member(ana, ben):
    iid = make_item(ana, make_list(ana))
    assert ben.patch(f"/api/items/{iid}", {"text": "x"}).status_code == 403
    assert ben.delete(f"/api/items/{iid}").status_code == 403
    assert ben.patch(f"/api/items/{uid()}", {"text": "x"}).status_code == 404
    assert ana.patch(f"/api/items/{iid}", {"text": ""}).status_code == 422
    assert ana.patch(f"/api/items/{iid}", {"due": "tomorrow"}).status_code == 422


def test_move_item(ana, ben):
    a, b = make_list(ana), make_list(ana)
    c = make_list(ben)
    share(ana, a, "ben")
    iid = make_item(ana, a)
    cursor = ben.sync()["cursor"]
    assert ana.patch(f"/api/items/{iid}", {"list_id": b}).json()["list_id"] == b
    assert iid in ben.sync(since=cursor)["removed_items"]
    assert ana.patch(f"/api/items/{iid}", {"list_id": c}).status_code == 403
    assert ana.get(f"/api/lists/{b}/items").json()[0]["id"] == iid


def test_delete_item_tombstone(ana, ben):
    lid = make_list(ana)
    share(ana, lid, "ben")
    iid = make_item(ana, lid)
    cursor = ben.sync()["cursor"]
    assert ana.delete(f"/api/items/{iid}").json() == {}
    pulled = next(i for i in ben.sync(since=cursor)["items"] if i["id"] == iid)
    assert pulled["deleted"] is True
    assert ana.get(f"/api/lists/{lid}/items").json() == []
    assert ana.delete(f"/api/items/{iid}").status_code == 404


def test_rename_and_delete_list(ana, ben):
    lid = make_list(ana, name="Old")
    share(ana, lid, "ben")
    cursor = ben.sync()["cursor"]
    assert ana.patch(f"/api/lists/{lid}", {"name": "New"}).json()["name"] == "New"
    assert next(x for x in ben.sync(since=cursor)["lists"] if x["id"] == lid)["name"] == "New"
    assert ana.patch(f"/api/lists/{lid}", {"name": ""}).status_code == 422
    other = make_list(ana)
    assert ben.patch(f"/api/lists/{other}", {"name": "x"}).status_code == 403
    assert ben.delete(f"/api/lists/{other}").status_code == 403
    cursor = ben.sync()["cursor"]
    assert ana.delete(f"/api/lists/{lid}").json() == {}
    assert next(x for x in ben.sync(since=cursor)["lists"] if x["id"] == lid)["deleted"] is True
    assert lid not in [x["id"] for x in ana.get("/api/lists").json()]


def test_requires_token(tc):
    for m, path in [("get", "/api/lists/x/items"), ("post", "/api/lists"), ("patch", "/api/items/x"),
                    ("delete", "/api/items/x"), ("patch", "/api/lists/x"), ("delete", "/api/lists/x")]:
        assert getattr(tc, m)(path).status_code == 401


def test_reset_page_headers(tc):
    r = tc.get("/reset")
    assert r.status_code == 200
    assert r.headers["clear-site-data"] == '"cache", "storage"'
    assert r.headers["cache-control"] == "no-store"
    assert "Reset done" in r.text


def test_client_log(tc, caplog):
    with caplog.at_level("WARNING", logger="todo_server.client"):
        r = tc.post("/api/client-log", json={"msg": "boom", "line": 3})
    assert r.status_code == 200
    assert "boom" in caplog.text
    assert tc.post("/api/client-log", content=b"x" * 9000).status_code == 413
    assert tc.post("/api/client-log", content=b"nope").status_code == 400
