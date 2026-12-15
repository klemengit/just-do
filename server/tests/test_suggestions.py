"""Clarify suggestions on inbox items, and the request for them that goes to the chat service."""

import pytest
from conftest import make_item, make_list, uid

from todo_server import bridge, db



def inbox_of(c):
    return c.get("/api/me").json()["inbox_id"]


def item_of(c, iid):
    return next(i for i in c.sync()["items"] if i["id"] == iid)


SUG = {"kind": "task", "text": "Call Ana", "state": "later", "area": "work", "why": "Not urgent"}


def test_put_sets_and_clears_and_syncs(ana):
    iid = make_item(ana, inbox_of(ana), "ana call")
    assert item_of(ana, iid)["suggestion"] is None
    cursor = ana.sync()["cursor"]
    r = ana.put(f"/api/items/{iid}/suggestion", {**SUG, "at": 1, "junk": "x"})
    assert r.status_code == 200, r.text
    s = r.json()["suggestion"]
    assert {k: s[k] for k in SUG} == SUG
    assert s["by"] == "ana" and s["at"] > 1 and "junk" not in s
    pulled = ana.sync(since=cursor)["items"]  # a new rev: every client pulls it
    assert [i["suggestion"]["kind"] for i in pulled if i["id"] == iid] == ["task"]
    assert ana.put(f"/api/items/{iid}/suggestion", None).json()["suggestion"] is None
    assert item_of(ana, iid)["suggestion"] is None


def test_suggestion_does_not_touch(ana):
    iid = make_item(ana, inbox_of(ana), "old", ts=1000)
    before = item_of(ana, iid)["touched_at"]
    ana.put(f"/api/items/{iid}/suggestion", SUG)
    assert item_of(ana, iid)["touched_at"] == before


@pytest.mark.parametrize("body,msg", [
    ({"text": "x"}, "kind"),
    ({"kind": "maybe"}, "kind"),
    ({"kind": "task", "state": "someday"}, "state"),
    ({"kind": "step", "first": "yes"}, "first"),
    ({"kind": "task", "text": 5}, "text"),
    ({"kind": "task", "why": "x" * 501}, "why"),
    ({"kind": "newproject", "name": "x" * 201}, "name"),
    ([1, 2], "dictionary"),
])
def test_put_validates(ana, body, msg):
    iid = make_item(ana, inbox_of(ana), "v")
    r = ana.put(f"/api/items/{iid}/suggestion", body)
    assert r.status_code == 422 and msg in r.json()["detail"], r.text


def test_every_clarify_kind_is_accepted(ana):
    inbox = inbox_of(ana)
    for k in ("now", "task", "step", "newproject", "list", "reference", "trash"):
        iid = make_item(ana, inbox, k)
        assert ana.put(f"/api/items/{iid}/suggestion", {"kind": k}).status_code == 200


def test_only_inbox_items_and_members(ana, ben):
    other = make_list(ana, name="Other")
    iid = make_item(ana, other, "x")
    assert ana.put(f"/api/items/{iid}/suggestion", SUG).status_code == 409
    assert ana.put(f"/api/items/{iid}/suggestion", None).status_code == 200  # clearing is always fine
    mine = make_item(ana, inbox_of(ana), "mine")
    assert ben.put(f"/api/items/{mine}/suggestion", SUG).status_code == 403
    assert ana.put(f"/api/items/{uid()}/suggestion", SUG).status_code == 404
    done = make_item(ana, inbox_of(ana), "done", done=True)
    assert ana.put(f"/api/items/{done}/suggestion", SUG).status_code == 409
    assert ana.tc.put(f"/api/items/{mine}/suggestion", json=SUG).status_code == 401


@pytest.mark.parametrize("fields", [{"list_id": None}, {"done": True}, {"deleted": True}])
def test_cleared_when_clarified(ana, fields):
    inbox = inbox_of(ana)
    tasks = ana.post("/api/me/tasks").json()["id"]
    iid = make_item(ana, inbox, "c")
    ana.put(f"/api/items/{iid}/suggestion", SUG)
    f = {k: (tasks if k == "list_id" else v) for k, v in fields.items()}
    ana.sync([{"entity": "item", "id": iid, "ts": db.now_ms() + 5, "fields": f}])
    assert item_of(ana, iid)["suggestion"] is None


def test_other_edits_keep_it_and_sync_cannot_set_it(ana):
    iid = make_item(ana, inbox_of(ana), "k")
    ana.put(f"/api/items/{iid}/suggestion", SUG)
    ana.sync([{"entity": "item", "id": iid, "ts": db.now_ms() + 5, "fields": {"text": "k2", "suggestion": None}}])
    it = item_of(ana, iid)
    assert it["text"] == "k2" and it["suggestion"]["kind"] == "task"


def test_agent_token_cannot_set_it(tc, conn, ana):
    iid = make_item(ana, inbox_of(ana), "a")
    conn.execute("INSERT INTO tokens (token_hash, user_id, device, created_at, kind) VALUES (?,?,?,?,'agent')",
                 (db.token_hash("old-agent"), ana.user["id"], "laptop", 1))
    r = tc.put(f"/api/items/{iid}/suggestion", json={"kind": "trash"}, headers={"Authorization": "Bearer old-agent"})
    assert r.status_code == 401
    assert item_of(ana, iid)["suggestion"] is None


def test_clarify_request_goes_to_the_bridge(ana):
    assert ana.post("/api/agent/suggest").json() == {"queued": False, "reason": "offline"}
    bridge._suggest_polled[ana.user["id"]] = db.now_ms()  # the chat service is waiting
    try:
        assert ana.post("/api/agent/suggest").json() == {"queued": True}
        assert ana.post("/api/agent/suggest").json() == {"queued": False, "reason": "running"}
    finally:
        bridge._suggest_polled.clear()
        bridge._suggest_asked.clear()
