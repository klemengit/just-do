import pytest

from conftest import make_item, make_list, uid
from todo_server import admin, db


def item(resp, iid):
    return next(i for i in resp["items"] if i["id"] == iid)


# --- auth ---------------------------------------------------------------------


def test_login_me_logout(tc):
    r = tc.post("/api/login", json={"username": "ANA", "password": "pw-ana", "device": "x"})
    assert r.status_code == 200
    body = r.json()
    assert body["user"].pop("inbox_id")
    assert body["user"].pop("email") is None and body["user"].pop("email_enabled") is False and body["user"].pop("has_chat") is False
    assert body["user"].pop("focus_limit") == 5
    assert body["user"].pop("tasks_id") is None and body["user"].pop("lists_wizard_at") is None
    assert body["user"].pop("areas") == [{"key": "work", "name": "Work"}, {"key": "personal", "name": "Personal"}]
    assert body["user"].pop("contexts") == []
    assert body["user"].pop("focus_on") is False and body["user"].pop("today_on") is False and body["user"].pop("style") == "gtd"
    assert [body["user"].pop(k) for k in ("review_enabled", "review_day", "review_time", "last_review_at", "review_snoozed_until")] \
        == [True, 5, "14:00", None, None]
    assert body["user"] == {"id": 1, "username": "ana", "display_name": "ana", "is_admin": False}
    h = {"Authorization": "Bearer " + body["token"]}
    assert tc.get("/api/me", headers=h).json()["username"] == "ana"
    assert len(tc.get("/api/users", headers=h).json()) == 3
    assert tc.post("/api/logout", headers=h).json() == {}
    assert tc.get("/api/me", headers=h).status_code == 401


def test_login_wrong_password_and_unknown_user(tc):
    for u, p in [("ana", "bad"), ("nobody", "x")]:
        r = tc.post("/api/login", json={"username": u, "password": p})
        assert r.status_code == 401
        assert isinstance(r.json()["detail"], str)


def test_requires_token(tc):
    for method, path in [("get", "/api/me"), ("get", "/api/lists"), ("get", "/api/stores"),
                         ("post", "/api/sync"), ("post", "/api/logout")]:
        assert getattr(tc, method)(path).status_code == 401
    assert tc.get("/api/me", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_token_stored_hashed(tc, conn, ana):
    rows = conn.execute("SELECT token_hash FROM tokens").fetchall()
    assert ana.token not in [r[0] for r in rows]


def test_revoke_tokens_cli(tc, conn, ana, monkeypatch):
    monkeypatch.setattr(db, "default_db_path", lambda: conn.execute("PRAGMA database_list").fetchone()[2])
    admin.main(["revoke-tokens", "ana"])
    assert ana.get("/api/me").status_code == 401


# --- sync basics -----------------------------------------------------------------


def test_new_user_has_inbox(ana):
    lists = ana.get("/api/lists").json()
    assert [l["name"] for l in lists] == ["Inbox"]
    assert lists[0]["members"] == [ana.user["id"]] and lists[0]["kind"] == "tasks"


def test_sync_create_update_delete(ana):
    lid = make_list(ana, "shopping", "Groceries")
    iid = uid()
    r = ana.sync([{"entity": "item", "id": iid, "ts": 2000,
                   "fields": {"list_id": lid, "text": "milk", "store": "Hofer"}}])
    it = item(r, iid)
    assert it["text"] == "milk" and it["store"] == "Hofer" and it["notes"] == ""
    assert it["done"] is False and it["done_at"] is None and it["deleted"] is False
    assert it["position"] == 2000 and it["created_at"] == 2000
    assert it["created_by"] == ana.user["id"]
    assert r["rejected"] == []
    assert lid in r["list_ids"]

    r2 = ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"done": True, "done_at": 3000}}],
                  since=r["cursor"])
    assert [i["id"] for i in r2["items"]] == [iid]
    assert item(r2, iid)["done"] is True and item(r2, iid)["text"] == "milk"
    assert r2["cursor"] > r["cursor"]

    r3 = ana.sync([{"entity": "item", "id": iid, "ts": 4000, "fields": {"deleted": True}}], since=r2["cursor"])
    assert item(r3, iid)["deleted"] is True
    # deleted records still appear in a full download
    assert item(ana.sync(), iid)["deleted"] is True
    # list delete hides it from /api/lists
    ana.sync([{"entity": "list", "id": lid, "ts": 5000, "fields": {"deleted": True}}])
    assert lid not in [l["id"] for l in ana.get("/api/lists").json()]


def test_pull_false(ana):
    r = ana.sync([], pull=False)
    assert set(r) == {"cursor", "rejected"}


def test_cursor_only_returns_newer(ana):
    lid = make_list(ana)
    c = ana.sync()["cursor"]
    r = ana.sync(since=c)
    assert r["lists"] == [] and r["items"] == [] and r["cursor"] == c
    assert lid in r["list_ids"]


def test_sync_ignores_server_fields(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    r = ana.sync([{"entity": "item", "id": iid, "ts": 9000,
                   "fields": {"rev": 999, "created_by": 77, "created_at": 1, "text": "x"}}])
    it = item(r, iid)
    assert it["created_by"] == ana.user["id"] and it["created_at"] == 1000 and it["rev"] != 999
    r = ana.sync([{"entity": "list", "id": lid, "ts": 9000, "fields": {"members": [5], "name": "N"}}])
    assert r["lists"][0]["members"] == [ana.user["id"]]


def test_malformed_changes_are_rejected_not_fatal(ana):
    lid = make_list(ana)
    r = ana.sync([
        {"entity": "item", "id": "a", "ts": "x", "fields": {}},
        {"entity": "item", "id": "b", "ts": 1, "fields": {"list_id": lid}},  # no text
        {"entity": "item", "id": "c", "ts": 1, "fields": {"list_id": lid, "text": "ok", "done": "yes"}},
        "junk",
    ])
    assert len(r["rejected"]) == 4


# --- per-field LWW -------------------------------------------------------------------


def test_older_ts_loses(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "milk", ts=1000)
    ana.sync([{"entity": "item", "id": iid, "ts": 5000, "fields": {"text": "oat milk"}}])
    r = ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"text": "old"}}])
    assert item(r, iid)["text"] == "oat milk"


def test_equal_ts_accepted(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "milk", ts=1000)
    r = ana.sync([{"entity": "item", "id": iid, "ts": 1000, "fields": {"text": "same-ts"}}])
    assert item(r, iid)["text"] == "same-ts"


def test_two_fields_from_two_clients_both_survive(tc, ana, login):
    ana2 = login("ana")  # second device
    lid = make_list(ana)
    iid = make_item(ana, lid, "milk", ts=1000)
    ana2.sync(since=0)
    # device 1 ticks done, device 2 (offline) edits text with an OLDER ts but a different field
    ana.sync([{"entity": "item", "id": iid, "ts": 5000, "fields": {"done": True, "done_at": 5000}}])
    r = ana2.sync([{"entity": "item", "id": iid, "ts": 4000, "fields": {"text": "milk 2l"}}])
    it = item(r, iid)
    assert it["done"] is True and it["done_at"] == 5000 and it["text"] == "milk 2l"


def test_late_change_with_mixed_fields(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "milk", ts=1000)
    ana.sync([{"entity": "item", "id": iid, "ts": 5000, "fields": {"text": "A"}}])
    r = ana.sync([{"entity": "item", "id": iid, "ts": 4000, "fields": {"text": "B", "notes": "n"}}])
    it = item(r, iid)
    assert it["text"] == "A" and it["notes"] == "n"


def test_idempotent_repeat(ana):
    lid = make_list(ana)
    ch = {"entity": "item", "id": uid(), "ts": 2000, "fields": {"list_id": lid, "text": "milk"}}
    r1 = ana.sync([ch])
    r2 = ana.sync([ch], since=r1["cursor"])
    assert r2["items"] == [] and r2["cursor"] == r1["cursor"]  # no spurious rev bump
    full = ana.sync()
    assert len([i for i in full["items"] if i["text"] == "milk"]) == 1
    # same list creation twice
    lch = {"entity": "list", "id": uid(), "ts": 10, "fields": {"name": "Z"}}
    ana.sync([lch])
    ana.sync([lch])
    assert [l["name"] for l in ana.get("/api/lists").json()].count("Z") == 1


# --- permissions -------------------------------------------------------------------------


def test_non_member_rejected(ana, ben):
    lid = make_list(ana)
    iid = make_item(ana, lid)
    r = ben.sync([
        {"entity": "item", "id": iid, "ts": 9000, "fields": {"text": "hacked"}},
        {"entity": "item", "id": uid(), "ts": 9000, "fields": {"list_id": lid, "text": "new"}},
        {"entity": "list", "id": lid, "ts": 9000, "fields": {"name": "mine now"}},
    ])
    assert [x["reason"] for x in r["rejected"]] == ["not a member"] * 3
    assert r["rejected"][0]["id"] == iid
    assert r["items"] == [] and lid not in r["list_ids"]
    full = ana.sync()
    assert item(full, iid)["text"] == "milk"
    assert [l for l in full["lists"] if l["id"] == lid][0]["name"] == "L"


def test_move_item_between_lists(ana, ben):
    a, b, other = make_list(ana, name="A"), make_list(ana, name="B"), make_list(ben, name="Ben")
    iid = make_item(ana, a)
    r = ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"list_id": b}}])
    assert item(r, iid)["list_id"] == b and r["rejected"] == []
    r = ana.sync([{"entity": "item", "id": iid, "ts": 4000, "fields": {"list_id": other}}])
    assert r["rejected"][0]["reason"] == "not a member"
    assert item(ana.sync(), iid)["list_id"] == b


def test_move_to_non_member_list_rejected_and_item_stays(ana, ben):
    a, theirs = make_list(ana, name="A"), make_list(ben, name="Theirs")
    iid = make_item(ana, a)
    r = ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"list_id": theirs}}])
    assert r["rejected"][0]["reason"] == "not a member"
    assert item(ana.sync(), iid)["list_id"] == a
    assert ben.sync()["items"] == []


def test_move_between_shared_and_private_lists(ana, ben):
    shared, private = make_list(ana, name="Shared"), make_list(ana, name="Private")
    ana.post(f"/api/lists/{shared}/members", {"username": "ben"})
    iid = make_item(ana, private, "secret")
    iid2 = make_item(ana, shared, "visible")
    cur = ben.sync()["cursor"]
    assert [i["id"] for i in ben.sync()["items"]] == [iid2]
    # private -> shared: ben gains the item
    ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"list_id": shared}}])
    got = ben.sync(since=cur)
    assert item(got, iid)["list_id"] == shared and got["removed_items"] == []
    cur = got["cursor"]
    # shared -> private: ben's next sync tells him to drop it; ana keeps it
    ana.sync([{"entity": "item", "id": iid, "ts": 4000, "fields": {"list_id": private}}])
    got = ben.sync(since=cur)
    assert got["removed_items"] == [iid] and got["items"] == []
    assert iid not in [i["id"] for i in ben.sync()["items"]]
    assert item(ana.sync(), iid)["list_id"] == private
    assert ana.sync(since=cur)["removed_items"] == []


def test_move_between_lists_both_members_see_keeps_item(ana, ben):
    a, b = make_list(ana, name="A"), make_list(ana, name="B")
    for lid in (a, b):
        ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    iid = make_item(ana, a)
    cur = ben.sync()["cursor"]
    ana.sync([{"entity": "item", "id": iid, "ts": 3000, "fields": {"list_id": b}}])
    got = ben.sync(since=cur)
    assert item(got, iid)["list_id"] == b and got["removed_items"] == []


def test_users_see_only_own_lists(ana, ben):
    make_list(ana, name="secret")
    assert "secret" not in [l["name"] for l in ben.get("/api/lists").json()]
    assert "secret" not in [l["name"] for l in ben.sync()["lists"]]


# --- membership ------------------------------------------------------------------------------


def test_membership_add_delivers_old_items(ana, ben):
    lid = make_list(ana, "shopping", "Shopping")
    iid = make_item(ana, lid, "bread", ts=1000)
    old = ben.sync()["cursor"]  # ben's cursor is already past the item's rev
    assert lid not in ben.sync(since=0)["list_ids"]
    r = ana.post(f"/api/lists/{lid}/members", {"username": "Ben"})
    assert r.status_code == 200
    assert sorted(r.json()["members"]) == [ana.user["id"], ben.user["id"]]
    got = ben.sync(since=old)
    assert lid in got["list_ids"]
    assert [l["id"] for l in got["lists"]] == [lid]
    assert item(got, iid)["text"] == "bread"
    # idempotent
    rev = ana.post(f"/api/lists/{lid}/members", {"username": "ben"}).json()["rev"]
    assert rev == r.json()["rev"]


def test_membership_remove(ana, ben):
    lid = make_list(ana, name="Shared")
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})
    assert lid in ben.sync()["list_ids"]
    r = ana.delete(f"/api/lists/{lid}/members/{ben.user['id']}")
    assert r.status_code == 200 and r.json()["members"] == [ana.user["id"]]
    got = ben.sync()
    assert lid not in got["list_ids"]
    # remaining member sees updated members
    assert lid in [l["id"] for l in ana.sync()["lists"]]


def test_membership_errors(ana, ben):
    lid = make_list(ana)
    assert ben.post(f"/api/lists/{lid}/members", {"username": "cy"}).status_code == 403
    assert ana.post(f"/api/lists/{lid}/members", {"username": "ghost"}).status_code == 404
    assert ana.post(f"/api/lists/{uid()}/members", {"username": "ben"}).status_code == 404
    assert ana.delete(f"/api/lists/{lid}/members/{ana.user['id']}").status_code == 400


# --- /api/items -----------------------------------------------------------------------------------


def test_items_endpoint_idempotent(ana):
    lid = make_list(ana, "shopping")
    body = {"id": uid(), "list_id": lid, "text": "milk", "store": "Hofer", "ts": 1763290000000}
    r1 = ana.post("/api/items", body)
    assert r1.status_code == 200
    r2 = ana.post("/api/items", body)
    assert r1.json() == r2.json()
    assert r1.json()["store"] == "Hofer" and r1.json()["created_at"] == 1763290000000
    assert len([i for i in ana.sync()["items"] if i["id"] == body["id"]]) == 1


def test_items_endpoint_permissions(ana, ben):
    lid = make_list(ana)
    r = ben.post("/api/items", {"id": uid(), "list_id": lid, "text": "x"})
    assert r.status_code == 403
    r = ana.post("/api/items", {"id": uid(), "list_id": lid, "text": "  "})
    assert r.status_code == 400
    assert ana.post("/api/items", {"text": "x"}).status_code == 422


# --- /api/stores ------------------------------------------------------------------------------------


def test_stores_order_case_and_limit(ana, ben):
    lid = make_list(ana, "shopping")
    make_item(ana, lid, "a", ts=1000, store="hofer")
    make_item(ana, lid, "b", ts=2000, store="Lidl")
    make_item(ana, lid, "c", ts=3000, store="HOFER")
    make_item(ana, lid, "d", ts=500, store="Spar")
    make_item(ana, lid, "e", ts=4000, store=None)
    assert ana.get("/api/stores").json() == ["Hofer", "Lidl", "Spar"]  # store-set spelling
    assert ben.get("/api/stores").json() == []  # not visible to non-members


def test_stores_split_comma_joined(ana):
    lid = make_list(ana, "shopping")
    make_item(ana, lid, "a", ts=1000, store="Lidl,  hofer , LIDL")
    make_item(ana, lid, "b", ts=2000, store="Spar")
    got = ana.get("/api/stores").json()
    assert got == ["Spar", "Lidl", "Hofer"]


def test_store_set_strips_commas(ana):
    r = ana.tc.put("/api/store-set", json={"stores": ["Lidl, Hofer", "Spar"]}, headers=ana.h)
    assert r.json() == ["Lidl Hofer", "Spar"]


def test_stores_max_50(ana):
    lid = make_list(ana, "shopping")
    for n in range(60):
        make_item(ana, lid, f"i{n}", ts=1000 + n, store=f"S{n}")
    s = ana.get("/api/stores").json()
    assert len(s) == 50 and s[0] == "S59"


def test_stores_recently_changed_store_counts_as_used(ana):
    lid = make_list(ana, "shopping")
    a = make_item(ana, lid, "a", ts=1000, store="Hofer")
    make_item(ana, lid, "b", ts=2000, store="Lidl")
    ana.sync([{"entity": "item", "id": a, "ts": 3000, "fields": {"store": "Spar"}}])
    assert ana.get("/api/stores").json() == ["Spar", "Lidl"]


# --- /api/store-set -----------------------------------------------------------------------------------


def test_store_set_defaults_and_is_per_user(ana, ben):
    assert ana.get("/api/store-set").json() == ["dm", "Lidl", "Hofer", "Spar", "Mercator"]
    r = ana.tc.put("/api/store-set", json={"stores": [" Lidl ", "@Aldi", "lidl", "", "Tuš"]}, headers=ana.h)
    assert r.status_code == 200 and r.json() == ["Lidl", "Aldi", "Tuš"]
    assert ben.get("/api/store-set").json() == ["dm", "Lidl", "Hofer", "Spar", "Mercator"]  # each user has their own
    ben.tc.put("/api/store-set", json={"stores": ["Spar"]}, headers=ben.h)
    assert ana.get("/api/store-set").json() == ["Lidl", "Aldi", "Tuš"]


def test_store_set_can_be_empty_and_is_limited(ana):
    assert ana.tc.put("/api/store-set", json={"stores": []}, headers=ana.h).json() == []
    assert ana.get("/api/store-set").json() == []
    r = ana.tc.put("/api/store-set", json={"stores": [f"S{n}" for n in range(31)]}, headers=ana.h)
    assert r.status_code == 422


def test_store_set_requires_token(tc):
    assert tc.get("/api/store-set").status_code == 401
    assert tc.put("/api/store-set", json={"stores": []}).status_code == 401


# --- admin CLI ----------------------------------------------------------------------------------------


def test_admin_add_user_creates_inbox(tmp_path, monkeypatch, capsys):
    path = tmp_path / "admin.db"
    monkeypatch.setenv("TODO_DB", str(path))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "secret")
    admin.main(["add-user", "Dora", "--display-name", "Dora D"])
    admin.main(["create-list", "Shopping", "--kind", "shopping", "--members", "dora"])
    admin.main(["list-users"])
    assert "Dora D" in capsys.readouterr().out
    conn = db.connect(path)
    names = [r[0] for r in conn.execute(
        "SELECT l.name FROM lists l JOIN list_members m ON m.list_id=l.id JOIN users u ON u.id=m.user_id"
        " WHERE u.username='Dora' ORDER BY l.name")]
    assert names == ["Inbox", "Shopping"]
    with pytest.raises(SystemExit):
        admin.main(["add-user", "dora"])
    with pytest.raises(SystemExit):
        admin.main(["create-list", "X", "--kind", "tasks", "--members", "ghost"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "newpw")
    admin.main(["passwd", "dora"])
    row = db.get_user_by_name(conn, "dora")
    assert db.verify_password(row["pw_hash"], "newpw") and not db.verify_password(row["pw_hash"], "secret")


# --- static files ----------------------------------------------------------------------------------------


def test_static_serving(env):
    tc, _, tmp = env
    web = tmp / "web"
    # web dir missing: server works, no index
    assert tc.get("/todo/").status_code == 404
    assert tc.get("/api/me").status_code == 401
    (web / "todo").mkdir(parents=True)
    (web / "todo" / "index.html").write_text("<h1>hi</h1>")
    (web / "sw.js").write_text("//kill")
    (web / "todo" / "sw.js").write_text("//sw")
    (web / "todo" / "manifest.webmanifest").write_text("{}")
    (web / "todo" / "app.js").write_text("//app")
    r = tc.get("/todo/")
    assert r.status_code == 200 and "hi" in r.text
    assert tc.get("/todo/some/deep/route").text == "<h1>hi</h1>"
    assert tc.get("/some/deep/route").status_code == 404
    # old root URLs go to /todo/ and keep the query
    for old in ("/", "/index.html"):
        r = tc.get(old + "?list=a&item=b", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "/todo/?list=a&item=b"
    assert tc.get("/", follow_redirects=False).headers["location"] == "/todo/"
    assert tc.get("/sw.js").text == "//kill"  # root kill switch for the old worker
    r = tc.get("/todo/sw.js")
    assert r.text == "//sw" and r.headers["cache-control"] == "no-cache"
    r = tc.get("/todo/manifest.webmanifest")
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers["content-type"].startswith("application/manifest+json")
    assert tc.get("/todo/app.js").status_code == 200
    assert tc.get("/todo/app.js").headers["cache-control"] == "no-cache"
    # unknown /api paths are 404, not index.html
    assert tc.get("/api/nope").status_code == 404
    # no path traversal
    (tmp / "secret.txt").write_text("s")
    assert tc.get("/..%2fsecret.txt").text != "s"


def test_item_store_uses_store_set_spelling_and_extends_set(ana):
    lid = make_list(ana, "shopping")
    ana.tc.put("/api/store-set", json={"stores": ["FeroTerm", "Lidl"]}, headers=ana.h)
    a, b = uid(), uid()
    r = ana.sync([{"entity": "item", "id": a, "ts": 2000,
                   "fields": {"list_id": lid, "text": "nails", "store": "feroterm, NewShop"}}])
    assert item(r, a)["store"] == "FeroTerm, NewShop"
    assert ana.get("/api/store-set").json() == ["FeroTerm", "Lidl", "NewShop"]
    r = ana.sync([{"entity": "item", "id": b, "ts": 3000,
                   "fields": {"list_id": lid, "text": "glue", "store": "NEWSHOP"}}])
    assert item(r, b)["store"] == "NewShop"
    assert ana.get("/api/store-set").json() == ["FeroTerm", "Lidl", "NewShop"]


def test_item_store_not_added_over_limit(ana):
    lid = make_list(ana, "shopping")
    ana.tc.put("/api/store-set", json={"stores": [f"S{n}" for n in range(30)]}, headers=ana.h)
    iid = uid()
    r = ana.sync([{"entity": "item", "id": iid, "ts": 2000,
                   "fields": {"list_id": lid, "text": "x", "store": "s3, Extra"}}])
    assert item(r, iid)["store"] == "S3, Extra"
    assert len(ana.get("/api/store-set").json()) == 30


def test_chat_link_follows_TODO_CHAT_URL(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from todo_server.app import create_app

    path = tmp_path / "t.db"
    db.init_db(path)
    db.add_user(db.connect(path), "ana", "pw")

    def start(url):
        if url:
            monkeypatch.setenv("TODO_CHAT_URL", url)
        else:
            monkeypatch.delenv("TODO_CHAT_URL", raising=False)
        tc = TestClient(create_app(path, tmp_path / "web"))
        tok = tc.post("/api/login", json={"username": "ana", "password": "pw"}).json()["token"]
        return tc, tc.get("/api/me", headers={"Authorization": f"Bearer {tok}"}).json()

    tc, me = start(None)
    assert me["has_chat"] is False and tc.get("/chat/").status_code == 404
    tc, me = start("https://chat.example.net/")
    assert me["has_chat"] is True and "https://chat.example.net/" in tc.get("/chat/").text
    with pytest.raises(ValueError):
        start("not a url")


def test_store_set_default_is_empty_without_setting(ana, monkeypatch):
    monkeypatch.delenv("TODO_DEFAULT_STORES")
    assert ana.get("/api/store-set").json() == []
