"""Calendar HTTP routes: sync, sharing, sources, OAuth."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import sqlite3
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from .. import db, gate, mailer, push, sync as todo_sync
from . import config, db as cdb, mirror, providers, reminders, sync as csync

OAUTH_STATE_MS = 10 * 60 * 1000
KINDS = ("google", "outlook")
DEFAULT_COLOR = "#3b82f6"


class CalSyncBody(BaseModel):
    since: todo_sync.SafeInt = 0
    pull: bool = True
    changes: list = Field(default=[], max_length=2000)


class MemberBody(BaseModel):
    user_id: todo_sync.SafeInt | None = None
    username: str | None = None  # either one; the username is for people the picker does not list


class SourceBody(BaseModel):
    kind: str
    url: str | None = None
    name: str | None = None
    server: str | None = None
    username: str | None = None
    password: str | None = None
    create_in: str | None = None


class SourcePatch(BaseModel):
    create_in: str | None = None


class ReminderSettingsBody(BaseModel):
    enabled: bool | None = None
    lead_min: todo_sync.SafeInt | None = None
    all_day_min: todo_sync.SafeInt | None = None
    push: bool | None = None
    email: bool | None = None


class SnoozeBody(BaseModel):
    event_id: str
    occ: str
    minutes: todo_sync.SafeInt = 10


class SelectBody(BaseModel):
    selected: list[str]


def _send_test_mail(msg) -> None:
    try:
        mailer.send(msg)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("test reminder email failed", exc_info=True)


def build_router(db_path, get_conn, get_user, vapid) -> APIRouter:
    r = APIRouter(prefix="/api/cal")
    test_limit = gate.RateLimit(3, 3600)  # test reminders per user and hour (they send push and mail)

    def load_cal(conn, cal_id: str, user, must_be_member=True) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM calendars WHERE id = ?", (cal_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "calendar not found")
        if must_be_member and not cdb.is_member(conn, cal_id, user["id"]):
            raise HTTPException(403, "not a member")
        return row

    # --- sync ---------------------------------------------------------------

    @r.post("/sync")
    def cal_sync(
        body: CalSyncBody, request: Request, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        rejected = []
        with db.tx(conn):
            for ch in body.changes:
                reason = csync.apply_change(conn, user["id"], ch)
                if reason:
                    cid = ch.get("id") if isinstance(ch, dict) else None
                    rejected.append({"id": cid, "reason": reason})
            result = {"cursor": db.current_rev(conn), "rejected": rejected}
            if body.pull:
                result.update(csync.pull(conn, user["id"], body.since, bool(request.scope.get("todo_public"))))
        return result

    # --- sharing ------------------------------------------------------------

    @r.post("/calendars/{cal_id}/members")
    def add_member(cal_id: str, body: MemberBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        with db.tx(conn):
            load_cal(conn, cal_id, user)
            if body.user_id is not None:
                target = conn.execute("SELECT id FROM users WHERE id = ?", (body.user_id,)).fetchone()
            elif body.username and body.username.strip():
                target = db.get_user_by_name(conn, body.username.strip())
            else:
                raise HTTPException(422, "user_id or username required")
            if target is None:
                raise HTTPException(404, "user not found")
            if cdb.add_member(conn, cal_id, target["id"]):
                cdb.bump_calendar(conn, cal_id, events=True)
            return cdb.calendar_json(conn, load_cal(conn, cal_id, user), user["id"])

    @r.delete("/calendars/{cal_id}/members/{user_id}")
    def remove_member(cal_id: str, user_id: int, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        with db.tx(conn):
            load_cal(conn, cal_id, user)
            members = cdb.members_of(conn, cal_id)
            if user_id in members:
                if len(members) == 1:
                    raise HTTPException(400, "cannot remove the last member")
                if user_id != user["id"] and cdb.owns_member_of(conn, cal_id, user_id):
                    raise HTTPException(403, "cannot remove the owner of a member")
                conn.execute("DELETE FROM cal_members WHERE calendar_id = ? AND user_id = ?", (cal_id, user_id))
                cdb.bump_calendar(conn, cal_id)
            row = load_cal(conn, cal_id, user, must_be_member=False)
            return cdb.calendar_json(conn, row, user["id"])

    # --- reminders ----------------------------------------------------------

    @r.get("/reminders")
    def get_reminders(user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        return {**reminders.get_settings(conn, user["id"]), "smtp": mailer.configured()}

    @r.put("/reminders")
    def put_reminders(body: ReminderSettingsBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        ch = body.model_dump(exclude_none=True)
        if "lead_min" in ch and not 0 <= ch["lead_min"] <= reminders.MAX_LEAD_MIN:
            raise HTTPException(422, "lead_min out of range")
        if "all_day_min" in ch and not 0 <= ch["all_day_min"] <= 1439:
            raise HTTPException(422, "all_day_min out of range")
        return {**reminders.set_settings(conn, user["id"], ch), "smtp": mailer.configured()}

    @r.post("/reminders/snooze")
    def snooze_reminder(body: SnoozeBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        if not 1 <= body.minutes <= reminders.SNOOZE_MAX_MIN:
            raise HTTPException(422, "minutes out of range")
        if not reminders.snooze(conn, user["id"], body.event_id, body.occ, body.minutes):
            raise HTTPException(404, "reminder not found")
        return {}

    @r.post("/reminders/test")
    def test_reminder(
        background: BackgroundTasks, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        """Send a test reminder to the user's devices and address. Sending happens after the answer, so a slow
        push service or mail server cannot hold the request; the answer says what was queued."""
        if not test_limit.allow(str(user["id"])):
            raise HTTPException(429, "too many test reminders, try again later", headers={"Retry-After": "600"})
        n = conn.execute("SELECT COUNT(*) FROM push_subs WHERE user_id = ?", (user["id"],)).fetchone()[0]
        cfg = reminders.get_settings(conn, user["id"])
        emailed = False
        if cfg["email"]:
            addr = conn.execute("SELECT email FROM users WHERE id = ?", (user["id"],)).fetchone()[0]
            if addr and mailer.configured():
                background.add_task(
                    _send_test_mail, mailer.build_event_reminder(addr, "Calendar reminders", "now", False, "Test",
                                                                "This is a test reminder.", "/calendar/")
                )
                emailed = True
        if n and cfg["push"]:
            background.add_task(
                push.notify_user,
                db_path, vapid, user["id"],
                {"title": "Calendar reminders", "body": "This is a test reminder.", "tag": "cal:test", "url": "/calendar/"},
                "calendar",
            )
        return {"devices": n if cfg["push"] else 0, "email": emailed}

    # --- config -------------------------------------------------------------

    @r.get("/config")
    def cal_config(user=Depends(get_user)):
        return {"google": config.oauth_enabled("google"), "outlook": config.oauth_enabled("outlook")}

    # --- sources ------------------------------------------------------------

    def load_source(conn, source_id: str, user) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM cal_sources WHERE id = ? AND user_id = ?", (source_id, user["id"])).fetchone()
        if row is None:
            raise HTTPException(404, "source not found")
        return row

    def check_create_in(kind: str, value: str | None) -> None:
        if value is None:
            return
        if kind != "ics":
            raise HTTPException(422, "create_in is only for ics sources")
        if value not in cdb.CREATE_IN:
            raise HTTPException(422, "create_in must be null or outlook")

    def source_out(conn, source_id: str) -> dict:
        return cdb.source_json(conn.execute("SELECT * FROM cal_sources WHERE id = ?", (source_id,)).fetchone())

    def select_calendar(conn, user_id: int, src, remote: dict) -> None:
        """Create the calendar row for a newly selected remote calendar."""
        cal_id = mirror.new_id()
        conn.execute(
            """INSERT INTO calendars (id, name, color, kind, source_id, remote_id, writable, owner, rev, field_ts)
               VALUES (?,?,?,?,?,?,?,?,?,'{}')""",
            (
                cal_id, remote.get("name") or "Calendar", remote.get("color") or DEFAULT_COLOR, src["kind"],
                src["id"], remote["remote_id"],
                int(mirror.calendar_writable(src["kind"], json.loads(src["creds"]), remote)), user_id, db.bump_rev(conn),
            ),
        )
        cdb.add_member(conn, cal_id, user_id)
        remote["selected"], remote["calendar_id"] = True, cal_id

    def set_remote(conn, source_id: str, remote: list[dict]) -> None:
        conn.execute("UPDATE cal_sources SET remote_cals = ? WHERE id = ?", (json.dumps(remote), source_id))

    @r.get("/sources")
    def list_sources(user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        rows = conn.execute("SELECT * FROM cal_sources WHERE user_id = ? ORDER BY rowid", (user["id"],)).fetchall()
        return [cdb.source_json(x) for x in rows]

    @r.post("/sources")
    async def add_source(
        body: SourceBody, request: Request, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        check_create_in(body.kind, body.create_in)
        if body.kind == "ics":
            url = (body.url or "").strip()
            if url.lower().startswith("webcal://"):
                url = "https://" + url[9:]
            if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
                raise HTTPException(422, "url must be an http(s) or webcal address")
            creds = {"url": url, "name": (body.name or "").strip()}
            label = creds["name"] or urlparse(url).netloc
        elif body.kind == "caldav":
            server = (body.server or "").strip()
            if not (server and body.username and body.password):
                raise HTTPException(422, "server, username and password required")
            if urlparse(server).scheme not in ("http", "https"):
                raise HTTPException(422, "server must be an http(s) address")
            creds = {"server": server, "username": body.username, "password": body.password}
            label = f"{body.username} @ {urlparse(server).netloc}"
        else:
            raise HTTPException(422, "kind must be ics or caldav")
        try:
            async with mirror.new_client() as client:
                try:
                    found = await providers.discover(body.kind, creds, client)
                except providers.ProviderError:
                    if mirror.blocked_reason(client):
                        raise HTTPException(422, "that address is not public; only internet calendars are allowed") from None
                    raise
        except providers.ProviderError as e:
            raise HTTPException(400, str(e)) from None
        remote = [
            {"remote_id": f["remote_id"], "name": f.get("name") or label, "color": f.get("color"), "selected": False, "calendar_id": None}
            for f in found
        ]
        if body.kind == "ics":
            remote = remote[:1]
            if remote and creds["name"]:
                remote[0]["name"] = creds["name"]
        sid = mirror.new_id()
        with db.tx(conn):
            conn.execute(
                "INSERT INTO cal_sources (id, user_id, kind, label, status, creds, remote_cals, create_in) VALUES (?,?,?,?,'ok',?,?,?)",
                (sid, user["id"], body.kind, label, json.dumps(creds), "[]", body.create_in),
            )
            src = conn.execute("SELECT * FROM cal_sources WHERE id = ?", (sid,)).fetchone()
            if body.kind == "ics" and remote:
                select_calendar(conn, user["id"], src, remote[0])
            set_remote(conn, sid, remote)
        if body.kind == "ics":
            async with mirror.new_client() as client:
                await mirror.mirror_source(db_path, sid, client)
        return source_out(conn, sid)

    @r.patch("/sources/{source_id}")
    def patch_source(
        source_id: str, body: SourcePatch, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        src = load_source(conn, source_id, user)
        if "create_in" not in body.model_fields_set:
            raise HTTPException(422, "create_in required")
        check_create_in(src["kind"], body.create_in)
        with db.tx(conn):
            conn.execute("UPDATE cal_sources SET create_in = ? WHERE id = ?", (body.create_in, source_id))
            for row in conn.execute("SELECT id FROM calendars WHERE source_id = ? AND deleted = 0", (source_id,)).fetchall():
                cdb.bump_calendar(conn, row["id"])
        return source_out(conn, source_id)

    @r.put("/sources/{source_id}/calendars")
    async def select_calendars(
        source_id: str,
        body: SelectBody,
        request: Request,
        user=Depends(get_user),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        src = load_source(conn, source_id, user)
        remote = json.loads(src["remote_cals"])
        known = {c["remote_id"] for c in remote}
        if any(s not in known for s in body.selected):
            raise HTTPException(422, "unknown calendar")
        added = False
        with db.tx(conn):
            for c in remote:
                want = c["remote_id"] in body.selected
                if want and not c.get("selected"):
                    select_calendar(conn, user["id"], src, c)
                    added = True
                elif not want and c.get("selected"):
                    if c.get("calendar_id"):
                        cdb.soft_delete_calendar(conn, c["calendar_id"], db.now_ms())
                    c["selected"], c["calendar_id"] = False, None
            set_remote(conn, source_id, remote)
        if added:
            async with mirror.new_client() as client:
                await mirror.mirror_source(db_path, source_id, client)
        return source_out(conn, source_id)

    @r.post("/sources/{source_id}/refresh")
    async def refresh_source(
        source_id: str, request: Request, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        load_source(conn, source_id, user)
        async with mirror.new_client() as client:
            await mirror.mirror_source(db_path, source_id, client, rediscover=True)
        return source_out(conn, source_id)

    @r.delete("/sources/{source_id}")
    def delete_source(source_id: str, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        src = load_source(conn, source_id, user)
        with db.tx(conn):
            for row in conn.execute("SELECT id FROM calendars WHERE source_id = ? AND deleted = 0", (source_id,)).fetchall():
                cdb.soft_delete_calendar(conn, row["id"], db.now_ms())
            conn.execute("DELETE FROM cal_sources WHERE id = ?", (src["id"],))
        return {}

    # --- OAuth --------------------------------------------------------------

    def redirect_uri(kind: str, request: Request) -> str:
        base = config.public_url() or str(request.base_url).rstrip("/")
        return f"{base}/api/cal/oauth/{kind}/callback"

    def provider_mod(kind: str):
        if kind not in KINDS:
            raise HTTPException(404, "unknown provider")
        if not config.oauth_enabled(kind):
            raise HTTPException(404, f"{kind} is not configured")
        return getattr(providers, kind)

    def bind_digest(nonce: str) -> str:
        return hashlib.sha256(nonce.encode()).hexdigest()[:32]

    @r.get("/oauth/{kind}/start")
    def oauth_start(
        kind: str, request: Request, response: Response, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        mod = provider_mod(kind)
        state = secrets.token_urlsafe(24)
        uri = redirect_uri(kind, request)
        if urlparse(uri).hostname == request.url.hostname:
            # Tie the flow to this browser: a cookie only it has, whose hash rides in the state. The provider sends
            # the browser back to the callback as a top-level GET, which a SameSite=Lax cookie survives.
            nonce = secrets.token_urlsafe(24)
            state += "." + bind_digest(nonce)
            response.set_cookie(
                f"cal_oauth_{kind}", nonce, max_age=OAUTH_STATE_MS // 1000, path="/api/cal/oauth/", httponly=True,
                samesite="lax", secure=request.url.scheme == "https",
            )
        else:  # the callback lands on another host: the cookie would not come back. Not bound; say so.
            logging.getLogger(__name__).warning(
                "oauth %s: TODO_PUBLIC_URL host differs from the host the flow started on; flow not bound to the browser", kind)
        with db.tx(conn):
            conn.execute("DELETE FROM cal_oauth_states WHERE created_at < ?", (db.now_ms() - OAUTH_STATE_MS,))
            conn.execute(
                "INSERT INTO cal_oauth_states (state, user_id, kind, created_at) VALUES (?,?,?,?)",
                (state, user["id"], kind, db.now_ms()),
            )
        return {"url": mod.auth_url(state, uri, config.provider_cfg(kind))}

    @r.get("/oauth/{kind}/callback")
    async def oauth_callback(
        kind: str,
        request: Request,
        code: str = "",
        state: str = "",
        error: str = "",
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        mod = provider_mod(kind)

        def done(resp):
            resp.delete_cookie(f"cal_oauth_{kind}", path="/api/cal/oauth/")
            return resp

        with db.tx(conn):  # single use
            st = conn.execute("SELECT * FROM cal_oauth_states WHERE state = ?", (state,)).fetchone()
            conn.execute("DELETE FROM cal_oauth_states WHERE state = ?", (state,))
        if st is None or st["kind"] != kind or db.now_ms() - st["created_at"] > OAUTH_STATE_MS:
            raise HTTPException(400, "invalid or expired state")
        if "." in state:  # started with a browser cookie: this must be the same browser
            nonce = request.cookies.get(f"cal_oauth_{kind}", "")
            if not nonce or not secrets.compare_digest(bind_digest(nonce), state.split(".", 1)[1]):
                raise HTTPException(400, "this sign-in was started in another browser; start it again here")
        if error or not code:
            return done(RedirectResponse(f"/calendar/?oauth_error={quote(error or 'no code')}#sources", status_code=302))
        try:
            async with mirror.new_client() as client:
                creds = await mod.exchange(code, redirect_uri(kind, request), config.provider_cfg(kind), client)
                found = await providers.discover(kind, creds, client)
        except providers.ProviderError as e:
            return done(RedirectResponse(f"/calendar/?oauth_error={quote(str(e)[:200])}#sources", status_code=302))
        label = creds.get("email") or creds.get("name") or kind
        remote_new = [
            {"remote_id": f["remote_id"], "name": f.get("name"), "color": f.get("color"),
             **({"writable": f["writable"]} if "writable" in f else {})}
            for f in found
        ]
        with db.tx(conn):
            existing = None
            for row in conn.execute("SELECT * FROM cal_sources WHERE user_id = ? AND kind = ?", (st["user_id"], kind)):
                if json.loads(row["creds"]).get("email") == creds.get("email"):
                    existing = row
                    break
            if existing is None:
                sid = mirror.new_id()
                conn.execute(
                    "INSERT INTO cal_sources (id, user_id, kind, label, status, creds, remote_cals) VALUES (?,?,?,?,'ok',?,?)",
                    (sid, st["user_id"], kind, label, json.dumps(creds), json.dumps(mirror._merge_remote([], remote_new))),
                )
            else:
                sid = existing["id"]
                merged = mirror._merge_remote(json.loads(existing["remote_cals"]), remote_new)
                conn.execute(
                    "UPDATE cal_sources SET creds = ?, label = ?, status = 'ok', error = NULL, remote_cals = ? WHERE id = ?",
                    (json.dumps(creds), label, json.dumps(merged), sid),
                )
                mirror.update_writable(conn, kind, creds, merged)
                mirror.retry_failed(conn, sid)
        return done(RedirectResponse("/calendar/#sources", status_code=302))

    return r
