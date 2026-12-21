"""Sources REST, OAuth, config and the mirror, with the providers monkeypatched."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from todo_server import db
from todo_server.cal import mirror, providers


class Fake:
    def __init__(self):
        self.remote = [{"remote_id": "r1", "name": "Work", "color": "#112233"},
                       {"remote_id": "r2", "name": "Fun", "color": "#445566"}]
        self.events = {}
        self.fail = None
        self.fresh = (None, False)

    def day(self, n):
        return (datetime.now(UTC) + timedelta(days=n)).strftime("%Y-%m-%d")

    def ev(self, ext, n=1, title="T", **f):
        return {"ext_id": ext, "title": title, "all_day": True, "start": self.day(n), "end": self.day(n + 1),
                "tz": None, "location": "", "notes": "", "url": None, "meeting_url": None, "attendees": None,
                "series_id": None, "occurrence_start": None, **f}


@pytest.fixture
def fake(monkeypatch):
    f = Fake()

    async def discover(kind, creds, client):
        if f.fail:
            raise f.fail
        return f.remote

    async def fetch(kind, creds, remote_id, start, end, client):
        if f.fail:
            raise f.fail
        return list(f.events.get(remote_id, []))

    async def ensure_fresh(kind, creds, cfg, client):
        return f.fresh[0] or creds, f.fresh[1]

    monkeypatch.setattr(providers, "discover", discover)
    monkeypatch.setattr(providers, "fetch", fetch)
    monkeypatch.setattr(providers, "ensure_fresh", ensure_fresh)

    async def load_scope(kind, creds, client):
        return None

    monkeypatch.setattr(providers, "load_scope", load_scope)
    return f


def add_ics(c, **kw):
    r = c.post("/api/cal/sources", {"kind": "ics", "url": "webcal://example.com/a.ics", "name": "Feed", **kw})
    assert r.status_code == 200, r.text
    return r.json()


def events_of(c):
    return c.post("/api/cal/sync", {"since": 0, "pull": True, "changes": []}).json()


def test_add_ics_source_mirrors_and_hides_creds(ana, fake, conn):
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    fake.events["feed"] = [fake.ev("a", title="One")]
    s = add_ics(ana)
    assert s["status"] == "ok" and s["last_sync"] and s["label"] == "Feed"
    cal = s["calendars"][0]
    assert cal["selected"] and cal["calendar_id"] and "creds" not in json.dumps(s)
    assert conn.execute("SELECT creds FROM cal_sources").fetchone()[0].count("https://example.com/a.ics") == 1
    out = events_of(ana)
    c = out["calendars"][0]
    assert c["kind"] == "ics" and c["writable"] is False and c["source_id"] == s["id"]
    assert [e["id"] for e in out["events"]] == [f"{cal['calendar_id']}:a"]
    assert ana.get("/api/cal/sources").json()[0]["id"] == s["id"]


def test_source_validation_and_isolation(ana, ben, fake):
    assert ana.post("/api/cal/sources", {"kind": "ics", "url": "ftp://x"}).status_code == 422
    assert ana.post("/api/cal/sources", {"kind": "caldav", "server": "https://x"}).status_code == 422
    assert ana.post("/api/cal/sources", {"kind": "bogus"}).status_code == 422
    fake.fail = providers.ProviderError("bad feed")
    r = ana.post("/api/cal/sources", {"kind": "ics", "url": "https://x/a.ics"})
    assert r.status_code == 400 and "bad feed" in r.text
    fake.fail = None
    s = add_ics(ana)
    assert ben.get("/api/cal/sources").json() == []
    assert ben.post(f"/api/cal/sources/{s['id']}/refresh").status_code == 404
    assert ben.delete(f"/api/cal/sources/{s['id']}").status_code == 404


def test_caldav_select_and_deselect(ana, fake):
    r = ana.post("/api/cal/sources", {"kind": "caldav", "server": "https://dav.example.com", "username": "u", "password": "p"})
    s = r.json()
    assert [c["selected"] for c in s["calendars"]] == [False, False] and '"p"' not in json.dumps(s)
    fake.events["r1"] = [fake.ev("a"), fake.ev("b", 2)]
    s = ana.put(f"/api/cal/sources/{s['id']}/calendars", {"selected": ["r1"]}).json()
    cid = s["calendars"][0]["calendar_id"]
    assert len(events_of(ana)["events"]) == 2
    assert ana.put(f"/api/cal/sources/{s['id']}/calendars", {"selected": ["zz"]}).status_code == 422
    s = ana.put(f"/api/cal/sources/{s['id']}/calendars", {"selected": []}).json()
    assert s["calendars"][0]["calendar_id"] is None
    out = events_of(ana)
    assert next(c for c in out["calendars"] if c["id"] == cid)["deleted"] is True
    assert all(e["deleted"] for e in out["events"])


def test_delete_source_soft_deletes_calendars(ana, fake):
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    fake.events["feed"] = [fake.ev("a")]
    s = add_ics(ana)
    assert ana.delete(f"/api/cal/sources/{s['id']}").status_code == 200
    out = events_of(ana)
    assert out["calendars"][0]["deleted"] and out["events"][0]["deleted"]
    assert ana.get("/api/cal/sources").json() == []


def _mirror(tmp_path, sid):
    asyncio.run(mirror.mirror_source(tmp_path / "t.db", sid, None))


def test_mirror_upsert_noop_softdelete(ana, fake, env):
    _, conn, tmp = env
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    fake.events["feed"] = [fake.ev("a"), fake.ev("b", 2)]
    s = add_ics(ana)
    cur = events_of(ana)["cursor"]
    _mirror(tmp, s["id"])
    assert events_of(ana)["cursor"] == cur  # nothing changed: no rev bump
    fake.events["feed"] = [fake.ev("a", title="Renamed")]  # a changed, b vanished
    _mirror(tmp, s["id"])
    out = {e["id"].split(":")[1]: e for e in ana.post("/api/cal/sync", {"since": cur, "changes": []}).json()["events"]}
    assert out["a"]["title"] == "Renamed" and out["b"]["deleted"] is True
    fake.events["feed"] = [fake.ev("a", title="Renamed"), fake.ev("b", 2)]  # b comes back
    _mirror(tmp, s["id"])
    assert {e["id"].split(":")[1]: e["deleted"] for e in events_of(ana)["events"]} == {"a": False, "b": False}


def test_mirror_keeps_events_outside_window(ana, fake, env):
    _, conn, tmp = env
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    fake.events["feed"] = [fake.ev("old", -200), fake.ev("far", 500), fake.ev("in", 3)]
    s = add_ics(ana)
    fake.events["feed"] = []
    _mirror(tmp, s["id"])
    st = {e["id"].split(":")[1]: e["deleted"] for e in events_of(ana)["events"]}
    assert st == {"old": False, "far": False, "in": True}


def test_mirror_error_and_reauth_keep_events(ana, fake, env):
    _, conn, tmp = env
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    fake.events["feed"] = [fake.ev("a")]
    s = add_ics(ana)
    fake.fail = providers.ProviderError("boom")
    _mirror(tmp, s["id"])
    got = ana.get("/api/cal/sources").json()[0]
    assert got["status"] == "error" and "boom" in got["error"]
    assert events_of(ana)["events"][0]["deleted"] is False
    fake.fail = providers.ReauthRequired("sign in again")
    _mirror(tmp, s["id"])
    assert ana.get("/api/cal/sources").json()[0]["status"] == "reauth"
    fake.fail = None
    _mirror(tmp, s["id"])
    got = ana.get("/api/cal/sources").json()[0]
    assert got["status"] == "ok" and got["error"] is None


def test_mirror_persists_refreshed_creds_and_refresh_endpoint(ana, fake, env):
    _, conn, tmp = env
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    s = add_ics(ana)
    fake.fresh = ({"url": "https://example.com/a.ics", "access_token": "new"}, True)
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}, {"remote_id": "extra", "name": "Extra", "color": None}]
    r = ana.post(f"/api/cal/sources/{s['id']}/refresh").json()
    assert "new" in conn.execute("SELECT creds FROM cal_sources").fetchone()[0]
    assert [c["remote_id"] for c in r["calendars"]] == ["feed", "extra"]
    assert [c["selected"] for c in r["calendars"]] == [True, False]


# --- OAuth -----------------------------------------------------------------------


@pytest.fixture
def oauth(monkeypatch):
    monkeypatch.setenv("CAL_GOOGLE_CLIENT_ID", "gid")
    monkeypatch.setenv("CAL_GOOGLE_CLIENT_SECRET", "gsecret")
    monkeypatch.setenv("TODO_PUBLIC_URL", "https://todo.example.com/")
    seen = {}

    def auth_url(state, redirect_uri, cfg):
        seen.update(state=state, redirect=redirect_uri, cfg=cfg)
        return f"https://accounts.example/auth?state={state}"

    async def exchange(code, redirect_uri, cfg, client):
        return {"access_token": "at", "refresh_token": "rt", "email": "me@example.com", "name": "Me"}

    monkeypatch.setattr(providers.google, "auth_url", auth_url)
    monkeypatch.setattr(providers.google, "exchange", exchange)
    return seen


def test_config(ana, monkeypatch):
    for k in ("CAL_GOOGLE_CLIENT_ID", "CAL_GOOGLE_CLIENT_SECRET", "CAL_MS_CLIENT_ID", "CAL_MS_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    assert ana.get("/api/cal/config").json() == {"google": False, "outlook": False}
    monkeypatch.setenv("CAL_MS_CLIENT_ID", "x")
    monkeypatch.setenv("CAL_MS_CLIENT_SECRET", "y")
    assert ana.get("/api/cal/config").json() == {"google": False, "outlook": True}
    assert ana.get("/api/cal/oauth/google/start").status_code == 404  # not configured


def test_oauth_flow(ana, ben, fake, oauth, tc):
    url = ana.get("/api/cal/oauth/google/start").json()["url"]
    assert oauth["redirect"] == "https://todo.example.com/api/cal/oauth/google/callback"
    state = oauth["state"]
    assert url.endswith(state)
    r = tc.get(f"/api/cal/oauth/google/callback?code=c&state={state}", follow_redirects=False)  # no bearer token
    assert r.status_code == 302 and r.headers["location"] == "/calendar/#sources"
    s = ana.get("/api/cal/sources").json()
    assert len(s) == 1 and s[0]["label"] == "me@example.com" and [c["selected"] for c in s[0]["calendars"]] == [False, False]
    assert ben.get("/api/cal/sources").json() == []
    # the state is single use
    assert tc.get(f"/api/cal/oauth/google/callback?code=c&state={state}", follow_redirects=False).status_code == 400
    # connecting the same account again updates the source
    ana.tc.put(f"/api/cal/sources/{s[0]['id']}/calendars", json={"selected": ["r1"]}, headers=ana.h)
    ana.get("/api/cal/oauth/google/start")
    tc.get(f"/api/cal/oauth/google/callback?code=c&state={oauth['state']}", follow_redirects=False)
    s2 = ana.get("/api/cal/sources").json()
    assert len(s2) == 1 and s2[0]["id"] == s[0]["id"] and s2[0]["calendars"][0]["selected"] is True


def test_oauth_state_checks(ana, oauth, tc, conn, monkeypatch):
    cb = lambda st, kind="google": tc.get(f"/api/cal/oauth/{kind}/callback?code=c&state={st}", follow_redirects=False)  # noqa: E731
    assert cb("").status_code == 400
    assert cb("forged").status_code == 400
    ana.get("/api/cal/oauth/google/start")
    conn.execute("UPDATE cal_oauth_states SET created_at = ?", (db.now_ms() - 11 * 60 * 1000,))
    assert cb(oauth["state"]).status_code == 400  # older than 10 minutes
    ana.get("/api/cal/oauth/google/start")
    monkeypatch.setenv("CAL_MS_CLIENT_ID", "x")
    monkeypatch.setenv("CAL_MS_CLIENT_SECRET", "y")
    assert cb(oauth["state"], "outlook").status_code == 400  # state belongs to another provider
    assert ana.get("/api/cal/sources").json() == []


def test_create_in_setting(ana, ben, fake, env):
    _, conn, tmp = env
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    fake.events["feed"] = [fake.ev("a")]
    s = add_ics(ana)
    assert s["create_in"] is None and events_of(ana)["calendars"][0]["create_in"] is None
    # validation
    assert ana.patch(f"/api/cal/sources/{s['id']}", {"create_in": "google"}).status_code == 422
    assert ana.patch(f"/api/cal/sources/{s['id']}", {}).status_code == 422
    assert ana.post("/api/cal/sources", {"kind": "ics", "url": "https://x/a.ics", "create_in": "bogus"}).status_code == 422
    cd = ana.post("/api/cal/sources", {"kind": "caldav", "server": "https://d", "username": "u", "password": "p", "create_in": "outlook"})
    assert cd.status_code == 422
    # share the calendar with ben, then set the option
    cal = s["calendars"][0]["calendar_id"]
    assert ana.post(f"/api/cal/calendars/{cal}/members", {"user_id": ben.user["id"]}).status_code == 200
    cur = events_of(ana)["cursor"]
    r = ana.patch(f"/api/cal/sources/{s['id']}", {"create_in": "outlook"})
    assert r.status_code == 200 and r.json()["create_in"] == "outlook"
    got = ana.post("/api/cal/sync", {"since": cur, "changes": []}).json()["calendars"]
    assert [c["create_in"] for c in got] == ["outlook"]  # rev bumped, owner sees it
    got_b = ben.post("/api/cal/sync", {"since": 0, "changes": []}).json()["calendars"]
    assert [c["create_in"] for c in got_b] == [None] and got_b[0]["writable"] is False
    assert ana.get("/api/cal/sources").json()[0]["create_in"] == "outlook"
    # a member who is not the owner cannot change it
    assert ben.patch(f"/api/cal/sources/{s['id']}", {"create_in": None}).status_code == 404
    # survives a refresh and a mirror run
    assert ana.post(f"/api/cal/sources/{s['id']}/refresh").json()["create_in"] == "outlook"
    _mirror(tmp, s["id"])
    assert events_of(ana)["calendars"][0]["create_in"] == "outlook"
    # switching off bumps the rev again
    cur = events_of(ana)["cursor"]
    assert ana.patch(f"/api/cal/sources/{s['id']}", {"create_in": None}).json()["create_in"] is None
    assert [c["create_in"] for c in ana.post("/api/cal/sync", {"since": cur, "changes": []}).json()["calendars"]] == [None]


def test_create_in_on_add(ana, fake):
    fake.remote = [{"remote_id": "feed", "name": "Feed", "color": None}]
    s = add_ics(ana, create_in="outlook")
    assert s["create_in"] == "outlook" and events_of(ana)["calendars"][0]["create_in"] == "outlook"
