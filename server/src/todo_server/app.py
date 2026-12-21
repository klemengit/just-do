"""FastAPI application: JSON API under /api plus the static PWA."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import sqlite3
import uuid
from pathlib import Path

import uvicorn
from fastapi import BackgroundTasks, Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field, StrictBool

from . import accounts, bridge, chat_moved, db, gate, links, live, push, repeat, signins, sync
from .cal import db as cal_db, mirror as cal_mirror, push as cal_push, reminders as cal_reminders, routes as cal_routes

SSE_KEEPALIVE_SEC = 25

authlog = logging.getLogger("todo_server.auth")

APP_DIRS = ("todo", "calendar", "admin")  # the apps, each served under /<dir>/ (admin: tailnet only, see gate.py)


def default_web_dir() -> Path:
    env = os.environ.get("TODO_WEB_DIR")
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parents[2].parent / "web"


MAX_PENDING_PER_USER = 5
HASH_SLOTS = accounts.HASH_SLOTS
MAX_SYNC_CHANGES = 2000  # per request; the clients send 200 at a time
PUBLIC_MAX_CONCURRENCY = 50  # open requests on the public listener
RETRY_PUBLIC_BIND_SEC = 60


class PendingPoll(BaseModel):
    pending_id: str
    secret: str


class SyncBody(BaseModel):
    since: sync.SafeInt = 0
    pull: bool = True
    changes: list = Field(default=[], max_length=MAX_SYNC_CHANGES)


class ItemBody(BaseModel):
    id: str
    list_id: str
    text: str = Field(max_length=sync.MAX_TEXT)
    store: str | None = None
    tags: list[str] | None = None
    notes: str | None = Field(default=None, max_length=sync.MAX_NOTES)
    due: str | None = None
    remind_at: str | None = None
    remind_email: bool | None = None
    repeat: str | None = None
    state: str | None = None
    waiting_for: str | None = Field(default=None, max_length=sync.MAX_WAITING_FOR)
    state_date: str | None = None
    parent_id: str | None = None
    kind: str | None = None
    name: str | None = Field(default=None, max_length=sync.MAX_NAME)
    goal: str | None = Field(default=None, max_length=sync.MAX_GOAL)
    parallel: bool | None = None
    area: str | None = Field(default=None, max_length=sync.MAX_AREA)
    context: str | None = Field(default=None, max_length=sync.MAX_AREA)
    ts: sync.SafeInt | None = None


class StoreSetBody(BaseModel):
    stores: list[str]


class ItemPatch(BaseModel):
    text: str | None = Field(default=None, max_length=sync.MAX_TEXT)
    store: str | None = None
    tags: list[str] | None = None
    done: bool | None = None
    due: str | None = None
    remind: str | None = None
    remind_email: bool | None = None
    repeat: str | None = None
    notes: str | None = Field(default=None, max_length=sync.MAX_NOTES)
    list_id: str | None = None
    state: str | None = None
    waiting_for: str | None = Field(default=None, max_length=sync.MAX_WAITING_FOR)
    state_date: str | None = None
    parent_id: str | None = None
    kind: str | None = None
    name: str | None = Field(default=None, max_length=sync.MAX_NAME)
    goal: str | None = Field(default=None, max_length=sync.MAX_GOAL)
    parallel: bool | None = None
    area: str | None = Field(default=None, max_length=sync.MAX_AREA)
    focus: bool | None = None
    context: str | None = Field(default=None, max_length=sync.MAX_AREA)


class AreaBody(BaseModel):
    key: str
    name: str


class MeBody(BaseModel):
    email: str | None = None
    password: str | None = None  # the current password; required to change the email address
    focus_limit: sync.SafeStrictInt | None = None
    review_enabled: StrictBool | None = None
    review_day: sync.SafeStrictInt | None = None
    review_time: str | None = None
    last_review_at: sync.SafeStrictInt | None = None
    review_snoozed_until: sync.SafeStrictInt | None = None
    lists_wizard_at: sync.SafeStrictInt | None = None
    areas: list[AreaBody] | None = None
    contexts: list[AreaBody] | None = None
    focus_on: StrictBool | None = None
    today_on: StrictBool | None = None
    style: str | None = None


class ListCreate(BaseModel):
    name: str = Field(max_length=sync.MAX_LIST_NAME)
    kind: str
    color: sync.SafeStrictInt | None = None
    checklist: StrictBool = False


class ListPatch(BaseModel):
    name: str | None = Field(default=None, max_length=sync.MAX_LIST_NAME)
    color: sync.SafeStrictInt | None = None
    checklist: StrictBool | None = None
    pinned: StrictBool | None = None
    pin_pos: sync.SafeNum | None = None


class MemberBody(BaseModel):
    username: str


class AdminUserCreate(BaseModel):
    username: str
    display_name: str = ""
    password: str


class AdminOwner(BaseModel):
    owner_id: sync.SafeInt | None


class AdminPassword(BaseModel):
    password: str


class AdminDisplayName(BaseModel):
    display_name: str


class AdminFlag(BaseModel):
    is_admin: bool


def purge_once(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        db.purge_deleted(conn)
        cal_db.purge_deleted(conn)
        signins.prune(conn)
    finally:
        conn.close()


async def purge_loop(db_path: Path) -> None:
    """Remove records deleted more than 180 days ago: at startup, then every 24 hours."""
    while True:
        try:
            await asyncio.to_thread(purge_once, db_path)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("trash purge failed")
        await asyncio.sleep(24 * 3600)


async def signin_loop(counter: signins.NotFoundCounter) -> None:
    """Write the public 404 counts to the database every 30 seconds."""
    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.to_thread(counter.flush)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("404 count flush failed")


def create_app(db_path: str | Path | None = None, web_dir: str | Path | None = None) -> FastAPI:
    db_path = Path(db_path) if db_path else db.default_db_path()
    web_root = Path(web_dir) if web_dir else default_web_dir()
    chat_url = chat_moved.check_url(os.environ["TODO_CHAT_URL"]) if os.environ.get("TODO_CHAT_URL") else None
    db.init_db(db_path)
    cal_db.init(db_path)
    vapid, vapid_public = push.load_vapid(db_path.parent / "vapid.json")
    not_found = signins.NotFoundCounter(db_path)
    sync.text_hook = lambda item_id, text: links.schedule(db_path, item_id, text)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        live.closing = False
        tasks = [
            asyncio.create_task(push.scheduler(db_path, vapid)),
            asyncio.create_task(purge_loop(db_path)),
            asyncio.create_task(signin_loop(not_found)),
            asyncio.create_task(cal_mirror.mirror_loop(db_path)),
            asyncio.create_task(cal_push.push_loop(db_path)),
            asyncio.create_task(cal_reminders.reminder_loop(db_path, vapid)),
        ]
        try:
            yield
        finally:
            live.close_all()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await asyncio.to_thread(not_found.flush)

    app = FastAPI(title="todo-server", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    accounts.add_validation_handler(app)

    acc = accounts.build(db_path, has_chat=bool(chat_url))
    get_conn, get_user, get_token, is_public, client_ip = acc.get_conn, acc.get_user, acc.get_token, acc.is_public, acc.client_ip
    poll_limit = gate.RateLimit(60, 60)  # polls of a pending sign-in, per client address
    app.state.throttle, app.state.throttle_public, app.state.poll_limit = acc.throttle, acc.throttle_public, poll_limit
    app.state.hash_slots, app.state.hash_slots_public, app.state.log_limit = acc.hash_slots, acc.hash_slots_public, acc.log_limit

    def load_list(conn, list_id: str, user, must_be_member=True) -> dict:
        row = conn.execute("SELECT * FROM lists WHERE id = ?", (list_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "list not found")
        if must_be_member and not db.is_member(conn, list_id, user["id"]):
            raise HTTPException(403, "not a member")
        return row

    app.include_router(cal_routes.build_router(db_path, get_conn, get_user, vapid))
    if chat_url:
        app.include_router(chat_moved.build_router(chat_url))

    @app.post("/api/agent/suggest")
    def request_suggestions(user=Depends(get_user)):
        """Clarify opened: the chat service, which waits at /api/bridge/suggest/wait, hears of it."""
        return bridge.request_suggestions(user["id"])

    app.include_router(bridge.build_router(db_path))

    # --- auth ---------------------------------------------------------------

    def public_login(conn, user, body: accounts.LoginBody, request: Request, background: BackgroundTasks):
        """The password was right, but on the public listener an admin must approve the device first."""
        route, raw_ip = "public", request.client.host if request.client else "?"
        cip = client_ip(request)
        now = db.now_ms()
        named = gate.clean_label(body.device)  # what the device calls itself: not to be trusted
        ua = gate.ua_summary(request.headers.get("user-agent"))
        label = named or ua
        code = f"{secrets.randbelow(1_000_000):06d}"  # the admin compares it with the one on the device's screen
        try:
            with db.tx(conn):
                conn.execute("DELETE FROM pending_devices WHERE expires_at <= ?", (now,))
                n = conn.execute(
                    "SELECT COUNT(*) FROM pending_devices WHERE user_id = ? AND status = 'pending'", (user["id"],)
                ).fetchone()[0]
                if n >= MAX_PENDING_PER_USER:
                    raise HTTPException(429, "too many sign-ins waiting for approval", headers={"Retry-After": "60"})
                secret = secrets.token_urlsafe(24)
                conn.execute(
                    "INSERT INTO pending_devices (id, user_id, device, ip, created_at, expires_at, code, ua) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (db.token_hash(secret), user["id"], named, cip, now, now + db.PENDING_MS, code, ua),
                )
        except HTTPException:
            signins.record(conn, route, body.username, raw_ip, "locked")
            raise
        signins.record(conn, route, body.username, raw_ip, "pending")
        authlog.warning("device waiting for approval: user=%r device=%r ip=%s", body.username.strip()[:64], label, cip)
        payload = {
            "title": "Sign-in request",
            "body": f"New device wants to sign in: {user['username']} \u00b7 {label} \u00b7 code {code[:3]} {code[3:]}",
            "url": "/admin/",
        }
        for (aid,) in conn.execute("SELECT id FROM users WHERE is_admin = 1").fetchall():
            background.add_task(push.notify_user, db_path, vapid, aid, payload, "todo")
        return JSONResponse(
            {"pending_id": db.token_public_id(db.token_hash(secret)), "secret": secret, "expires_at": now + db.PENDING_MS,
             "code": code},
            status_code=202,
        )

    app.include_router(accounts.build_router(acc, vapid_public, public_login))

    @app.post("/api/login/pending")
    def login_pending(body: PendingPoll, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
        """Poll of a device waiting for approval: pending, rejected, expired, or approved (with the token, once).

        The secret is in the body, not the URL, so it stays out of access logs."""
        if not poll_limit.allow(request.client.host if request.client else "?"):
            raise HTTPException(429, "too many requests", headers={"Retry-After": "30"})
        pid = db.token_hash(body.secret)
        now = db.now_ms()
        row = conn.execute("SELECT * FROM pending_devices WHERE id = ?", (pid,)).fetchone()
        if row is not None and db.token_public_id(row["id"]) != body.pending_id:
            row = None  # id and secret do not belong together
        if row is None or row["expires_at"] <= now:
            if row is not None:
                with db.tx(conn):
                    conn.execute("DELETE FROM pending_devices WHERE id = ?", (pid,))
            return {"status": "expired"}
        if row["status"] == "pending":
            return {"status": "pending", "expires_at": row["expires_at"], "code": row["code"]}
        if row["status"] == "rejected":
            return {"status": "rejected"}
        with db.tx(conn):  # approved: hand out the token exactly once
            took = conn.execute("DELETE FROM pending_devices WHERE id = ? AND status = 'approved'", (pid,)).rowcount
            if not took:
                return {"status": "expired"}
            user = conn.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
            token = db.create_token(conn, user["id"], row["device"] or row["ua"] or "Unknown device", "public", client_ip(request))
        return {"status": "approved", **accounts.login_json(user, token, acc.has_chat)}

    @app.patch("/api/me")
    def patch_me(
        body: MeBody, request: Request, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        sent = body.model_fields_set
        try:
            email = db.clean_email(body.email) if "email" in sent else user["email"]
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        if email != user["email"]:
            # An address change redirects reminder mail, so a stolen token alone must not do it.
            if not body.password:
                raise HTTPException(403, "current password required to change the email address")
            raw_ip = request.client.host if request.client else "?"
            limits = acc.throttle_public if is_public(request) else acc.throttle
            if not acc.check_password(limits, "me:" + user["username"].casefold()[:64], raw_ip, user["pw_hash"], body.password):
                raise HTTPException(403, "wrong password")
        limit = user["focus_limit"]
        if "focus_limit" in sent:
            if body.focus_limit is None or not 0 <= body.focus_limit <= 100:
                raise HTTPException(422, "focus_limit must be 0 to 100")
            limit = body.focus_limit
        review = {}
        if "review_enabled" in sent:
            if body.review_enabled is None:
                raise HTTPException(422, "review_enabled must be true or false")
            review["review_enabled"] = int(body.review_enabled)
        if "review_day" in sent:
            if body.review_day is None or not 0 <= body.review_day <= 6:
                raise HTTPException(422, "review_day must be 0 (Sunday) to 6 (Saturday)")
            review["review_day"] = body.review_day
        if "review_time" in sent:
            if body.review_time is None or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", body.review_time):
                raise HTTPException(422, "review_time must be HH:MM")
            review["review_time"] = body.review_time
        for k in ("last_review_at", "review_snoozed_until", "lists_wizard_at"):  # null clears them
            if k in sent:
                if getattr(body, k) is not None and getattr(body, k) < 0:
                    raise HTTPException(422, f"{k} must be a time in ms or null")
                review[k] = getattr(body, k)
        for k in ("focus_on", "today_on"):
            if k in sent:
                if getattr(body, k) is None:
                    raise HTTPException(422, f"{k} must be true or false")
                review[k] = int(getattr(body, k))
        if "style" in sent:
            if body.style not in ("gtd", "simple"):
                raise HTTPException(422, "style must be gtd or simple")
            review["style"] = body.style
        if "contexts" in sent:  # null or [] = none
            try:
                review["contexts"] = None if not body.contexts else json.dumps(db.clean_contexts(body.contexts))
            except ValueError as e:
                raise HTTPException(422, str(e)) from None
        if "areas" in sent:  # null goes back to the defaults
            try:
                review["areas"] = None if body.areas is None else json.dumps(db.clean_areas(body.areas))
            except ValueError as e:
                raise HTTPException(422, str(e)) from None
        with db.tx(conn):
            conn.execute("UPDATE users SET email = ?, focus_limit = ? WHERE id = ?", (email, limit, user["id"]))
            for k, v in review.items():
                conn.execute(f"UPDATE users SET {k} = ? WHERE id = ?", (v, user["id"]))
        if limit != user["focus_limit"] or review:
            live.notify([user["id"]])  # the user's other devices read the new settings on their next sync
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        return accounts.me_json(row, acc.has_chat)

    @app.post("/api/me/tasks")
    def my_tasks_list(user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        """The caller's private "Tasks" list, created on the first call. Every call returns the same list."""
        with db.tx(conn):
            lid = db.ensure_tasks_list(conn, user["id"])
        row = conn.execute("SELECT * FROM lists WHERE id = ?", (lid,)).fetchone()
        return db.list_json_for(conn, row, user["id"])

    @app.get("/api/users")
    def users(request: Request, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        return db.visible_users(conn, user["id"], is_public(request))

    # --- reads --------------------------------------------------------------

    @app.get("/api/lists")
    def lists(user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        rows = conn.execute(
            """SELECT l.* FROM lists l JOIN list_members m ON m.list_id = l.id
               WHERE m.user_id = ? AND l.deleted = 0 ORDER BY l.position, l.id""",
            (user["id"],),
        ).fetchall()
        return [db.list_json_for(conn, r, user["id"]) for r in rows]

    @app.get("/api/stores")
    def stores(user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        rows = conn.execute(
            """SELECT i.store, i.field_ts, i.created_at, i.rev
               FROM items i JOIN list_members m ON m.list_id = i.list_id
               JOIN lists l ON l.id = i.list_id
               WHERE m.user_id = ? AND i.store IS NOT NULL AND i.deleted = 0 AND l.deleted = 0""",
            (user["id"],),
        ).fetchall()
        used = []
        for r in rows:
            used_at = db.field_ts_of(r).get("store", r["created_at"])
            used.append((used_at, r["rev"], r["store"]))
        used.sort(reverse=True)
        out, seen = [], set()
        for _, _, joined in used:
            for name in joined.split(","):
                name = name.strip()
                if name and name.casefold() not in seen:
                    seen.add(name.casefold())
                    out.append(name)
            if len(out) >= 50:
                break
        return out[:50]

    @app.get("/api/store-set")
    def get_store_set(user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        return db.get_store_set(conn, user["id"])

    @app.put("/api/store-set")
    def put_store_set(
        body: StoreSetBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        out, seen = [], set()
        for name in body.stores:
            name = " ".join(name.replace(",", " ").split()).lstrip("@").strip()
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                out.append(name[:40])
        if len(out) > 30:
            raise HTTPException(422, "At most 30 stores.")
        db.set_store_set(conn, out, uid=user["id"])
        return out

    # --- live updates ---------------------------------------------------------

    def _auth_for_stream(authorization: str | None, public: bool, ip: str | None) -> int:
        conn = db.connect(db_path)
        try:
            scheme, _, token = (authorization or "").partition(" ")
            user = db.user_for_token(conn, token.strip(), public, ip) if scheme.lower() == "bearer" and token else None
            if user is None:
                raise HTTPException(401, "not authenticated")
            return user["id"]
        finally:
            conn.close()

    @app.get("/api/events")
    async def events(request: Request, authorization: str | None = Header(None)):
        """Server-sent events: `changed` whenever something the user can see changed."""
        uid = await run_in_threadpool(_auth_for_stream, authorization, is_public(request), client_ip(request))  # no connection is held while streaming

        async def stream():
            ev = live.subscribe(uid)
            try:
                ev.set()  # one `changed` right after connecting
                while not live.closing:
                    try:
                        await asyncio.wait_for(ev.wait(), SSE_KEEPALIVE_SEC)
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    if live.closing:
                        break
                    ev.clear()
                    yield f"event: changed\ndata: {live.version(uid)}\n\n"
            finally:
                live.unsubscribe(uid, ev)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # --- writes -------------------------------------------------------------

    @app.post("/api/sync")
    def sync_endpoint(
        body: SyncBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        rejected = []
        with db.tx(conn):
            for ch in body.changes:
                reason = sync.apply_change(conn, user["id"], ch)
                if reason:
                    cid = ch.get("id") if isinstance(ch, dict) else None
                    rejected.append({"id": cid, "reason": reason})
            result = {"cursor": db.current_rev(conn), "rejected": rejected}
            if body.pull:
                result.update(sync.pull(conn, user["id"], body.since))
        return result

    @app.post("/api/items")
    def add_item(body: ItemBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        fields = {"list_id": body.list_id, "text": body.text}
        for k in ("store", "tags", "notes", "due", "remind_at", "remind_email", "repeat", "state", "waiting_for", "state_date", "parent_id",
                  "kind", "name", "goal", "parallel", "area", "context"):
            if getattr(body, k) is not None:
                fields[k] = getattr(body, k)
        change = {"entity": "item", "id": body.id, "ts": body.ts or db.now_ms(), "fields": fields}
        with db.tx(conn):
            if body.parent_id is not None and not sync._parent_ok(conn, body.id, body.list_id, body.parent_id):
                raise HTTPException(422, "invalid parent")
            reason = sync.apply_change(conn, user["id"], change)
            if reason:
                raise HTTPException(403 if reason == "not a member" else 400, reason)
            row = conn.execute("SELECT * FROM items WHERE id = ?", (body.id,)).fetchone()
        return db.item_json(row)

    # --- agent-friendly REST wrappers over the sync write path --------------

    def write(conn, user, entity: str, rid: str, fields: dict, floor: int = 0) -> None:
        """Apply fields like a sync push. ts is above the stored field timestamps so the write wins."""
        change = {"entity": entity, "id": rid, "ts": max(db.now_ms(), floor + 1), "fields": fields}
        reason = sync.apply_change(conn, user["id"], change)
        if reason:
            raise HTTPException(403 if reason == "not a member" else 422, reason)

    def with_focus(conn, user, row) -> dict:
        """Item record plus the caller's own Focus flag."""
        on = conn.execute(
            "SELECT active FROM item_focus WHERE user_id = ? AND item_id = ?", (user["id"], row["id"])
        ).fetchone()
        return {**db.item_json(row), "focus": bool(on and on[0] and not row["done"] and row["state"] == "normal")}

    def load_item(conn, item_id: str, user) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM items WHERE id = ? AND deleted = 0", (item_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "item not found")
        if not db.is_member(conn, row["list_id"], user["id"]):
            raise HTTPException(403, "not a member")
        return row

    @app.get("/api/lists/{list_id}/items")
    def list_items(
        list_id: str,
        done: str = "all",
        state: str = "all",
        context: str | None = None,
        user=Depends(get_user),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        if done not in ("true", "false", "all"):
            raise HTTPException(422, "done must be true, false or all")
        if state != "all" and state not in sync.STATES:
            raise HTTPException(422, "state must be normal, waiting, later or all")
        load_list(conn, list_id, user)
        sql = "SELECT * FROM items WHERE list_id = ? AND deleted = 0"
        args: list = [list_id]
        if done != "all":
            sql += f" AND done = {1 if done == 'true' else 0}"
        if state != "all":
            sql += " AND state = ?"
            args.append(state)
        if context is not None:  # "" = items with no context
            sql += " AND context IS NULL" if context == "" else " AND context = ?"
            if context != "":
                args.append(context)
        rows = conn.execute(sql + " ORDER BY position, id", args).fetchall()
        kids: dict[str, list[int]] = {}
        for pid, d in conn.execute(
            "SELECT parent_id, done FROM items WHERE list_id = ? AND deleted = 0 AND parent_id IS NOT NULL", (list_id,)
        ):
            n = kids.setdefault(pid, [0, 0])
            n[0] += 1 - d
            n[1] += 1
        out = []
        for r in rows:
            rec = with_focus(conn, user, r)
            if r["id"] in kids:  # a project: how many subtasks are open, how many there are
                rec["subtasks_open"], rec["subtasks_total"] = kids[r["id"]]
            out.append(rec)
        return out

    @app.get("/api/focus")
    def get_focus(user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        """The caller's Focus tasks (open, Normal), with their own flag set."""
        return [{**db.item_json(r), "focus": True} for r in sync.focus_items(conn, user["id"])]

    @app.post("/api/lists")
    def create_list(body: ListCreate, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        list_id = str(uuid.uuid4())
        with db.tx(conn):
            fields = {"name": body.name, "kind": body.kind}
            if body.checklist:
                fields["checklist"] = True
            if body.color is not None:
                fields["color"] = body.color
            write(conn, user, "list", list_id, fields)
            row = conn.execute("SELECT * FROM lists WHERE id = ?", (list_id,)).fetchone()
            return db.list_json_for(conn, row, user["id"])

    @app.patch("/api/lists/{list_id}")
    def rename_list(
        list_id: str, body: ListPatch, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        with db.tx(conn):
            row = load_list(conn, list_id, user)
            if row["deleted"]:
                raise HTTPException(404, "list not found")
            fields = {
                k: getattr(body, k)
                for k in ("name", "color", "checklist", "pinned", "pin_pos")
                if k in body.model_fields_set
            }
            if "name" in fields and fields["name"] is None:
                raise HTTPException(422, "name must not be null")
            for k in ("checklist", "pinned"):
                if k in fields and fields[k] is None:
                    raise HTTPException(422, f"{k} must not be null")
            if not fields:
                raise HTTPException(422, "name, color, checklist, pinned or pin_pos required")
            write(conn, user, "list", list_id, fields, max(db.field_ts_of(row).values(), default=0))
            row = conn.execute("SELECT * FROM lists WHERE id = ?", (list_id,)).fetchone()
            return db.list_json_for(conn, row, user["id"])

    @app.delete("/api/lists/{list_id}")
    def delete_list(list_id: str, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        with db.tx(conn):
            row = load_list(conn, list_id, user)
            write(conn, user, "list", list_id, {"deleted": True}, max(db.field_ts_of(row).values(), default=0))
        return {}

    @app.patch("/api/items/{item_id}")
    def patch_item(
        item_id: str, body: ItemPatch, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        sent = body.model_fields_set
        fields = {}
        for k in ("text", "store", "tags", "due", "notes", "list_id", "repeat", "state", "waiting_for", "state_date", "parent_id",
                  "kind", "name", "goal", "parallel", "area", "context"):
            if k in sent:
                fields[k] = getattr(body, k)
        for k in ("state", "kind", "parallel"):
            if k in sent and getattr(body, k) is None:
                raise HTTPException(422, f"invalid value for {k}")
        if "focus" in sent and body.focus is None:
            raise HTTPException(422, "invalid value for focus")
        if "remind" in sent:
            fields["remind_at"] = body.remind
        if "remind_email" in sent:
            if body.remind_email is None:
                raise HTTPException(422, "invalid value for remind_email")
            fields["remind_email"] = body.remind_email
        ts = db.now_ms()
        if "done" in sent:
            if body.done is None:
                raise HTTPException(422, "invalid value for done")
            fields["done"] = body.done
            fields["done_at"] = ts if body.done else None
        with db.tx(conn):
            row = load_item(conn, item_id, user)
            if fields.get("parent_id") is not None and not sync._parent_ok(
                conn, item_id, fields.get("list_id", row["list_id"]), fields["parent_id"]
            ):
                raise HTTPException(422, "invalid parent: it must be a task of the same list that is not a subtask itself, and a task with subtasks cannot become one")
            if fields.get("done") is True:
                rule = fields["repeat"] if "repeat" in fields else row["repeat"]
                if rule:
                    # Ticking a repeating task keeps it open and moves it to the next occurrence.
                    try:
                        due = fields["due"] if "due" in fields else row["due"]
                        remind = fields["remind_at"] if "remind_at" in fields else row["remind_at"]
                        fields["due"], fields["remind_at"] = repeat.next_occurrence(rule, due, remind)
                    except ValueError as e:
                        raise HTTPException(422, str(e))
                    fields["done"] = False
                    fields["done_at"] = None
            fts = db.field_ts_of(row)
            floor = max((fts.get(k, 0) for k in fields), default=0)
            if fields:
                write(conn, user, "item", item_id, fields, floor)
            if "focus" in sent:
                prev = conn.execute(
                    "SELECT ts FROM item_focus WHERE user_id = ? AND item_id = ?", (user["id"], item_id)
                ).fetchone()
                sync.set_focus(conn, user["id"], item_id, max(db.now_ms(), (prev[0] if prev else 0) + 1), body.focus)
            out = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            return with_focus(conn, user, out) if "focus" in sent else db.item_json(out)

    @app.put("/api/items/{item_id}/suggestion")
    def put_suggestion(
        item_id: str, body: dict | None = Body(None), user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        """Set (object) or clear (null) the Clarify suggestion of an inbox item. List members may do
        it; setting it on an item that is no longer in the Inbox is a 409."""
        if body is not None:
            try:
                body = sync.clean_suggestion(body)
            except ValueError as e:
                raise HTTPException(422, str(e))
            body.setdefault("by", user["username"])
            body["at"] = db.now_ms()
        with db.tx(conn):
            row = load_item(conn, item_id, user)
            if body is not None and (row["done"] or row["parent_id"] or not db.is_inbox(conn, row["list_id"])):
                raise HTTPException(409, "the item is not in the Inbox any more")
            sync.set_suggestion(conn, row, body, db.now_ms())
            return db.item_json(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())

    @app.delete("/api/items/{item_id}")
    def delete_item(item_id: str, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)):
        with db.tx(conn):
            row = load_item(conn, item_id, user)
            floor = max(db.field_ts_of(row).get("deleted", 0), 0)
            write(conn, user, "item", item_id, {"deleted": True}, floor)
        return {}

    @app.post("/api/lists/{list_id}/members")
    def add_member(
        list_id: str, body: MemberBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        with db.tx(conn):
            load_list(conn, list_id, user)
            if db.is_tasks_list(conn, list_id):
                raise HTTPException(422, "the Tasks list is private")
            target = db.get_user_by_name(conn, body.username.strip())
            if target is None:
                raise HTTPException(404, "user not found")
            if db.add_list_member(conn, list_id, target["id"]):
                db.bump_list_and_items(conn, list_id)
            row = load_list(conn, list_id, user)
            return db.list_json_for(conn, row, user["id"])

    @app.delete("/api/lists/{list_id}/members/{user_id}")
    def remove_member(
        list_id: str, user_id: int, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        removed = False
        with db.tx(conn):
            load_list(conn, list_id, user)
            members = db.members_of(conn, list_id)
            if user_id in members:
                if len(members) == 1:
                    raise HTTPException(400, "cannot remove the last member")
                if user_id != user["id"] and db.owns_member_of(conn, list_id, user_id):
                    raise HTTPException(403, "cannot remove the owner of a member")
                conn.execute(
                    "DELETE FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, user_id)
                )
                db.bump_list_and_items(conn, list_id)
                removed = True
            row = load_list(conn, list_id, user, must_be_member=False)
            result = db.list_json_for(conn, row, user["id"])
        if removed:
            live.notify([user_id])  # no longer a member, so the commit hook skips them
        return result

    # --- admin --------------------------------------------------------------

    def get_admin(user=Depends(get_user)) -> sqlite3.Row:
        if not user["is_admin"]:
            raise HTTPException(403, "admin only")
        return user

    def admin_user_json(conn, uid: int) -> dict:
        r = conn.execute(
            """SELECT u.*,
                 (SELECT COUNT(*) FROM list_members m JOIN lists l ON l.id = m.list_id
                   WHERE m.user_id = u.id AND l.deleted = 0) AS n_lists,
                 (SELECT COUNT(*) FROM tokens t WHERE t.user_id = u.id) AS n_tokens,
                 (SELECT MAX(created_at) FROM tokens t WHERE t.user_id = u.id) AS last_seen
               FROM users u WHERE u.id = ?""",
            (uid,),
        ).fetchone()
        return {
            **db.self_json(r),
            "owner_id": r["owner_id"],
            "lists": r["n_lists"],
            "tokens": r["n_tokens"],
            "last_seen": r["last_seen"],
        }

    def admin_target(conn, user_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "no such user")
        return row

    @app.get("/api/admin/users")
    def admin_users(admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)):
        ids = [r[0] for r in conn.execute("SELECT id FROM users ORDER BY id")]
        return [admin_user_json(conn, i) for i in ids]

    @app.post("/api/admin/users", status_code=201)
    def admin_create_user(
        body: AdminUserCreate, admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)
    ):
        username = body.username.strip()
        if not username or not body.password:
            raise HTTPException(422, "username and password are required")
        try:
            uid = db.add_user(conn, username, body.password, body.display_name.strip() or None)
        except sqlite3.IntegrityError:
            raise HTTPException(409, "username taken") from None
        return admin_user_json(conn, uid)

    @app.post("/api/admin/users/{user_id}/password")
    def admin_password(
        user_id: int,
        body: AdminPassword,
        admin=Depends(get_admin),
        token: str = Depends(get_token),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        admin_target(conn, user_id)
        if not body.password:
            raise HTTPException(422, "password must not be empty")
        with db.tx(conn):
            conn.execute(
                "UPDATE users SET pw_hash = ? WHERE id = ?", (db.hash_password(body.password), user_id)
            )
            # A reset ends every login and push subscription of that user; changing your own password keeps
            # only the device you are on. Bridge keys stay.
            ended = db.end_logins(conn, user_id, db.token_hash(token) if user_id == admin["id"] else None)
        return {"logins_ended": ended}

    @app.patch("/api/admin/users/{user_id}")
    def admin_rename(
        user_id: int,
        body: AdminDisplayName,
        admin=Depends(get_admin),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        admin_target(conn, user_id)
        name = body.display_name.strip()
        if not name:
            raise HTTPException(422, "display_name must not be empty")
        with db.tx(conn):
            conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (name, user_id))
        return admin_user_json(conn, user_id)

    @app.post("/api/admin/users/{user_id}/revoke-tokens")
    def admin_revoke(user_id: int, admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)):
        admin_target(conn, user_id)
        with db.tx(conn):
            n = db.end_logins(conn, user_id)
        return {"revoked": n}

    @app.get("/api/admin/users/{user_id}/tokens")
    def admin_tokens(
        user_id: int,
        authorization: str = Header(),
        admin=Depends(get_admin),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        admin_target(conn, user_id)
        mine = db.token_hash(get_token(authorization))
        rows = conn.execute(
            "SELECT * FROM tokens WHERE user_id = ? ORDER BY created_at DESC, token_hash", (user_id,)
        )
        return [
            {
                "id": db.token_public_id(r["token_hash"]),
                "device": r["device"],
                "created_at": r["created_at"],
                "last_used_at": r["last_used_at"],
                "current": r["token_hash"] == mine,
            }
            for r in rows
        ]

    @app.delete("/api/admin/users/{user_id}/tokens/{token_id}")
    def admin_delete_token(
        user_id: int,
        token_id: str,
        admin=Depends(get_admin),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        admin_target(conn, user_id)
        with db.tx(conn):
            n = conn.execute(
                "DELETE FROM tokens WHERE user_id = ? AND substr(token_hash, 1, 12) = ?",
                (user_id, token_id),
            ).rowcount
        if n == 0:
            raise HTTPException(404, "no such token")
        return {}

    @app.post("/api/admin/users/{user_id}/admin")
    def admin_flag(
        user_id: int,
        body: AdminFlag,
        admin=Depends(get_admin),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        admin_target(conn, user_id)
        try:
            db.set_admin(conn, user_id, body.is_admin)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return admin_user_json(conn, user_id)

    @app.post("/api/admin/users/{user_id}/owner")
    def admin_owner(
        user_id: int,
        body: AdminOwner,
        admin=Depends(get_admin),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        admin_target(conn, user_id)
        try:
            db.set_owner(conn, user_id, body.owner_id)
        except ValueError as e:
            raise HTTPException(404 if str(e) == "no such owner" else 400, str(e)) from None
        return admin_user_json(conn, user_id)

    # --- devices ---------------------------------------------------------------

    @app.get("/api/admin/devices")
    def admin_devices(
        admin=Depends(get_admin), token: str = Depends(get_token), conn: sqlite3.Connection = Depends(get_conn)
    ):
        mine = db.token_hash(token)
        rows = conn.execute(
            "SELECT t.*, u.username FROM tokens t JOIN users u ON u.id = t.user_id WHERE t.kind = 'user' "
            "ORDER BY t.user_id, t.created_at DESC, t.token_hash"
        )
        return [accounts.device_json(r, mine) for r in rows]

    @app.delete("/api/admin/devices/{device_id}")
    def admin_revoke_device(device_id: str, admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)):
        with db.tx(conn):
            n = conn.execute(
                "DELETE FROM tokens WHERE kind = 'user' AND substr(token_hash, 1, 12) = ?", (device_id,)
            ).rowcount
        if n == 0:
            raise HTTPException(404, "no such device")
        return {}

    @app.get("/api/admin/pending")
    def admin_pending(admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)):
        rows = conn.execute(
            "SELECT p.*, u.username, u.display_name FROM pending_devices p JOIN users u ON u.id = p.user_id "
            "WHERE p.status = 'pending' AND p.expires_at > ? ORDER BY p.created_at",
            (db.now_ms(),),
        )
        return [
            {"id": db.token_public_id(r["id"]), "user_id": r["user_id"], "username": r["username"],
             "display_name": r["display_name"], "label": r["device"] or r["ua"] or "Unknown device", "ip": r["ip"],
             "named": r["device"] or None, "ua": r["ua"], "code": r["code"],
             "created_at": r["created_at"], "expires_at": r["expires_at"]}
            for r in rows
        ]

    @app.get("/api/admin/signins")
    def admin_signins(admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)):
        """Sign-in attempts and public probing: recent events, and per-day totals for 30 days."""
        not_found.flush()
        return signins.report(conn)

    def decide_pending(conn, pid: str, admin, status: str) -> None:
        now = db.now_ms()
        who = conn.execute(
            "SELECT u.username, p.ip FROM pending_devices p JOIN users u ON u.id = p.user_id "
            "WHERE substr(p.id, 1, 12) = ?", (pid,)).fetchone()
        with db.tx(conn):
            n = conn.execute(
                "UPDATE pending_devices SET status = ?, decided_by = ?, expires_at = MAX(expires_at, ?) "
                "WHERE substr(id, 1, 12) = ? AND status = 'pending' AND expires_at > ?",
                # an approved sign-in stays collectable for a short while even if it was approved at the last minute
                (status, admin["id"], now + 2 * 60 * 1000 if status == "approved" else 0, pid, now),
            ).rowcount
        if n == 0:
            raise HTTPException(404, "no such pending sign-in")
        authlog.warning("pending sign-in %s by %r: id=%s", status, admin["username"], pid)
        if who:
            signins.record(conn, "public", who["username"], who["ip"], status)

    @app.post("/api/admin/pending/{pending_id}/approve")
    def admin_approve(pending_id: str, admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)):
        decide_pending(conn, pending_id, admin, "approved")
        return {}

    @app.post("/api/admin/pending/{pending_id}/reject")
    def admin_reject(pending_id: str, admin=Depends(get_admin), conn: sqlite3.Connection = Depends(get_conn)):
        decide_pending(conn, pending_id, admin, "rejected")
        return {}

    # --- static PWA ---------------------------------------------------------

    app.add_middleware(gate.Gate, on_not_found=not_found.add)  # allowlist of the public listener, body limit, security headers

    @app.get("/{path:path}", include_in_schema=False)
    def static(path: str, request: Request):
        if path in ("", "index.html"):
            # Todo lives at /todo/; old links (/?list=..&item=..) keep their query.
            q = request.url.query
            return RedirectResponse("/todo/" + (f"?{q}" if q else ""), status_code=307)
        return accounts.serve_file(web_root, path, APP_DIRS)

    return app


class _FollowerServer(uvicorn.Server):
    """Second listener: the first one handles the signals, so this one does not install handlers."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def keep_public_running(make_server, stopped, retry_sec: float = RETRY_PUBLIC_BIND_SEC, tick: float = 0.1) -> None:
    """Run the public listener; if it cannot start or dies, log it and try again later.

    uvicorn ends a failed start with SystemExit, which must not take the main listener with it.
    `make_server()` returns a fresh server each time; `stopped()` says the main listener is done."""
    log = logging.getLogger("todo_server")
    while not stopped():
        server = make_server()
        try:
            await server.serve()
            return  # asked to stop
        except (SystemExit, OSError) as e:
            log.error("public listener failed (%r); the main listener keeps running, retrying in %ss", e, retry_sec)
        except Exception:  # noqa: BLE001
            log.exception("public listener crashed; retrying in %ss", retry_sec)
        waited = 0.0
        while waited < retry_sec and not stopped():
            await asyncio.sleep(tick)
            waited += tick


async def serve_both(app, host: str, port: int, public_host: str, public_port: int) -> None:
    """Run the main listener and, if `public_port` is set, the public one on the same event loop.

    The app's lifespan (background tasks) runs once, under the main listener; the public one
    only gets requests marked public. It stops when the main one stops, and a failure of the
    public one (port taken, crash) never stops the main one."""
    main_server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, timeout_graceful_shutdown=3, forwarded_allow_ips=gate.LOOPBACK_LIST))
    gate.hide_query_in_access_log()
    if not public_port:
        await main_server.serve()
        return
    current: list = []

    def make_public():
        srv = _FollowerServer(uvicorn.Config(
            gate.mark_public(app), host=public_host, port=public_port, lifespan="off", timeout_graceful_shutdown=3,
            limit_concurrency=PUBLIC_MAX_CONCURRENCY, http=gate.PublicProtocol,
            forwarded_allow_ips=gate.LOOPBACK_LIST,
        ))
        gate.hide_query_in_access_log()
        current[:] = [srv]
        return srv

    main_task = asyncio.create_task(main_server.serve())
    public_task = asyncio.create_task(keep_public_running(make_public, main_task.done))

    async def follow() -> None:
        while not main_task.done():
            if main_server.should_exit:
                for srv in current:
                    srv.should_exit = True
            await asyncio.sleep(0.1)
        for srv in current:
            srv.should_exit = True

    await asyncio.gather(main_task, public_task, follow())


def main() -> None:
    os.umask(0o077)  # database, backups and key files: owner only
    gate.setup_public_log()
    port = int(os.environ.get("TODO_PORT", "8000"))
    public_port = int(os.environ.get("TODO_PUBLIC_PORT") or 0)  # 0 or unset: no public listener
    if public_port == port:
        raise SystemExit("TODO_PUBLIC_PORT must differ from TODO_PORT")
    asyncio.run(serve_both(
        create_app(), os.environ.get("TODO_HOST", "127.0.0.1"), port,
        os.environ.get("TODO_PUBLIC_HOST", "127.0.0.1"), public_port,
    ))
