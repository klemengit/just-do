"""Accounts: users' sign-in, tokens, devices and push subscriptions of the todo server (app.py)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import db, gate, mailer, push, signins

log = logging.getLogger("todo_server.client")
authlog = logging.getLogger("todo_server.auth")

NO_CACHE = {"Cache-Control": "no-cache"}
MIME = {".webmanifest": "application/manifest+json"}
HASH_SLOTS = 3  # password checks running at once (argon2 uses ~64 MB each)

RESET_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reset app</title>
<style>body{font:16px system-ui,sans-serif;padding:24px;color-scheme:light dark}</style></head>
<body><p id="m">Resetting...</p><p><a href="./">Back to the app</a></p>
<script>
(async () => {
  const m = document.getElementById('m');
  try {
    if (navigator.serviceWorker) {
      for (const r of await navigator.serviceWorker.getRegistrations()) await r.unregister();
    }
    if (self.caches) for (const k of await caches.keys()) await caches.delete(k);
    const names = indexedDB.databases
      ? (await indexedDB.databases()).map((d) => d.name) : ['todo'];
    for (const n of names) {
      await new Promise((res) => {
        const q = indexedDB.deleteDatabase(n);
        q.onsuccess = q.onerror = q.onblocked = () => res();
      });
    }
    m.textContent = 'Reset done';
  } catch (e) {
    m.textContent = 'Reset failed: ' + e;
  }
})();
</script></body></html>
"""
_reset_js = RESET_PAGE.split("<script>", 1)[1].split("</script>", 1)[0]
RESET_CSP = gate.CSP.replace(
    "script-src 'self'",
    "script-src 'sha256-" + base64.b64encode(hashlib.sha256(_reset_js.encode()).digest()).decode() + "'",
)


CONFIRM_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reset app</title>
<style>body{font:16px system-ui,sans-serif;padding:24px;color-scheme:light dark}</style></head>
<body><p>This clears the saved data of the app on this device: its offline copy, its settings and its sign-in.
Changes not yet sent to the server are lost.</p>
<form method="get" action="/reset"><button type="submit">Reset app</button></form>
<p><a href="/">Cancel</a></p></body></html>
"""


def reset_allowed(headers) -> bool:
    """A reset may wipe the device's data only when the user asked for it here: the request comes from this
    site's own pages (`same-origin`) or was typed or bookmarked (`none`), and loads a page. Browsers that
    send no such headers are let through. Any other request, such as a link on another website, gets a
    page with a button instead."""
    site, dest = headers.get("sec-fetch-site"), headers.get("sec-fetch-dest")
    return site in (None, "same-origin", "none") and dest in (None, "document")


class LoginBody(BaseModel):
    username: str
    password: str
    device: str = ""


class PushKeys(BaseModel):
    p256dh: str = Field(max_length=128)
    auth: str = Field(max_length=64)


class PushSubBody(BaseModel):
    endpoint: str = Field(max_length=push.MAX_ENDPOINT)
    keys: PushKeys
    app: str | None = None


class PushUnsubBody(BaseModel):
    endpoint: str = Field(max_length=push.MAX_ENDPOINT)


@dataclass
class Accounts:
    """The request dependencies and limits of one app, made by `build`."""

    db_path: Path
    get_conn: Callable
    get_user: Callable
    get_token: Callable
    is_public: Callable
    client_ip: Callable
    check_password: Callable
    throttle: gate.LoginThrottle
    throttle_public: gate.LoginThrottle
    hash_slots: Any  # password checks of the tailnet listener
    hash_slots_public: Any  # and of the public one: a flood there must not use up the tailnet's
    log_limit: gate.RateLimit
    has_chat: bool = False  # a chat service is linked: the apps show their "Open Chat" link


def build(db_path: Path, has_chat: bool = False) -> Accounts:
    def get_conn():
        conn = db.connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    def get_user(
        request: Request, conn: sqlite3.Connection = Depends(get_conn), authorization: str | None = Header(None)
    ) -> sqlite3.Row:
        scheme, _, token = (authorization or "").partition(" ")
        user = (
            db.user_for_token(conn, token.strip(), is_public(request), client_ip(request))
            if scheme.lower() == "bearer" and token
            else None
        )
        if user is None:
            raise HTTPException(401, "not authenticated")
        return user

    def is_public(request: Request) -> bool:
        """True when the request came in on the public listener (set by the listener, not by the client)."""
        return bool(request.scope.get("todo_public"))

    def client_ip(request: Request) -> str | None:
        """Coarse address (/24 or /48) of the client; behind the proxy, uvicorn has put the real one in `client`."""
        return gate.coarse_ip(request.client.host if request.client else None)

    # Separate failure counts per listener: guessing on the public one must not lock anyone out on the tailnet.
    throttle, throttle_public = gate.LoginThrottle(), gate.LoginThrottle()
    # Password hashing is slow and takes memory: only a few at once, the rest are turned away at once.
    hash_slots = threading.BoundedSemaphore(HASH_SLOTS)
    hash_slots_public = threading.BoundedSemaphore(HASH_SLOTS)
    log_limit = gate.RateLimit(30, 60)  # client-log posts per client address

    def check_password(limits, key: str, raw_ip: str, pw_hash: str | None, password: str) -> bool:
        """Verify under the failure limits and the hashing slots; 429 when either says wait.

        A wrong password is counted as a failure here. The attempt counts as in flight while it is hashed."""
        wait = limits.begin(key, raw_ip)
        if wait:
            raise HTTPException(429, "too many attempts, try again later", headers={"Retry-After": str(wait)})
        slots = hash_slots_public if limits is throttle_public else hash_slots
        try:
            if not slots.acquire(blocking=False):
                raise HTTPException(429, "server busy, try again in a moment", headers={"Retry-After": "2"})
            try:
                ok = db.verify_password(pw_hash, password)
            finally:
                slots.release()
        finally:
            limits.end(key, raw_ip)
        if not ok:
            limits.fail(key, raw_ip)
        return ok

    def get_token(authorization: str = Header()) -> str:
        return authorization.partition(" ")[2].strip()

    return Accounts(db_path, get_conn, get_user, get_token, is_public, client_ip, check_password, throttle,
                    throttle_public, hash_slots, hash_slots_public, log_limit, has_chat)


def login_json(user, token: str, has_chat: bool = False) -> dict:
    return {"token": token, "user": me_json(user, has_chat)}


def me_json(user, has_chat: bool = False) -> dict:
    return {**db.self_json(user), "email_enabled": mailer.configured(), "has_chat": has_chat}


def device_json(r, mine: str | None = None, hide_tailnet_ip: bool = False) -> dict:
    out = {
        "id": db.token_public_id(r["token_hash"]),
        "label": r["device"] or "Unknown device",
        "route": r["route"],
        "created_at": r["created_at"],
        "last_used_at": r["last_used_at"],
        "last_ip": None if hide_tailnet_ip and r["route"] != "public" else r["last_ip"],
        "current": r["token_hash"] == mine,
    }
    if "username" in r.keys():
        out.update(user_id=r["user_id"], username=r["username"])
    return out


def add_validation_handler(app: FastAPI) -> None:
    """A 422 answers {"detail": "<field>: <reason>"}, like every other error."""

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        msg = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'] if p != 'body')}: {e['msg']}" for e in exc.errors()
        )
        return JSONResponse({"detail": msg or "invalid request"}, status_code=422)


def build_router(acc: Accounts, vapid_public: str, public_login: Callable) -> APIRouter:
    """Login, logout, the caller's own account and devices, push subscriptions, /reset and the client error log.

    `public_login(conn, user, body, request, background)` answers a correct password on the public listener."""
    router = APIRouter()
    db_path, get_conn, get_user, get_token = acc.db_path, acc.get_conn, acc.get_user, acc.get_token
    is_public, client_ip, check_password = acc.is_public, acc.client_ip, acc.check_password
    throttle, throttle_public, log_limit = acc.throttle, acc.throttle_public, acc.log_limit

    @router.post("/api/login")
    def login(
        body: LoginBody,
        request: Request,
        background: BackgroundTasks,
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        public = is_public(request)
        raw_ip = request.client.host if request.client else "?"
        name = body.username.strip()
        key = name.casefold()[:64]
        limits = throttle_public if public else throttle
        if public:  # so the proxy setup can be checked: client is what uvicorn took, XFF is what the proxy sent
            authlog.debug("public login attempt: client=%s x-forwarded-for=%r", raw_ip, request.headers.get("x-forwarded-for"))
        route = "public" if public else "tailnet"
        user = db.get_user_by_name(conn, name)
        try:
            ok = check_password(limits, key, raw_ip, user["pw_hash"] if user else None, body.password)
        except HTTPException as e:
            if e.status_code == 429:  # failure limits or hashing slots: refused before the password was checked
                signins.record(conn, route, body.username, raw_ip, "locked")
            raise
        if not ok:
            signins.record(conn, route, body.username, raw_ip, "fail")
            raise HTTPException(401, "invalid username or password")
        limits.success(key, raw_ip)
        if not public:
            with db.tx(conn):
                token = db.create_token(conn, user["id"], body.device)
            signins.record(conn, route, body.username, raw_ip, "ok")
            return login_json(user, token, acc.has_chat)
        return public_login(conn, user, body, request, background)

    @router.post("/api/logout")
    def logout(
        user=Depends(get_user), token: str = Depends(get_token), conn: sqlite3.Connection = Depends(get_conn)
    ):
        with db.tx(conn):
            conn.execute("DELETE FROM tokens WHERE token_hash = ?", (db.token_hash(token),))
        return {}

    @router.get("/api/me")
    def me(user=Depends(get_user)):
        return me_json(user, acc.has_chat)

    @router.get("/api/me/devices")
    def my_devices(
        request: Request,
        user=Depends(get_user),
        token: str = Depends(get_token),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        mine = db.token_hash(token)
        rows = conn.execute(
            "SELECT * FROM tokens WHERE user_id = ? AND kind = 'user' ORDER BY created_at DESC, token_hash",
            (user["id"],),
        )
        return [device_json(r, mine, hide_tailnet_ip=is_public(request)) for r in rows]

    @router.delete("/api/me/devices/{device_id}")
    def delete_my_device(
        device_id: str,
        request: Request,
        user=Depends(get_user),
        token: str = Depends(get_token),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        # From the internet a token may end public devices and itself, not the user's tailnet devices.
        scope = " AND (route = 'public' OR token_hash = ?)" if is_public(request) else ""
        args = (user["id"], device_id, *((db.token_hash(token),) if scope else ()))
        with db.tx(conn):
            n = conn.execute(
                "DELETE FROM tokens WHERE user_id = ? AND kind = 'user' AND substr(token_hash, 1, 12) = ?" + scope,
                args,
            ).rowcount
        if n == 0:
            raise HTTPException(404, "no such device")
        return {}

    # --- push ---------------------------------------------------------------

    @router.get("/api/push/key")
    def push_key(user=Depends(get_user)):
        return {"key": vapid_public}

    @router.post("/api/push/subscribe")
    def push_subscribe(
        body: PushSubBody, user=Depends(get_user), token: str = Depends(get_token),
        conn: sqlite3.Connection = Depends(get_conn),
    ):
        # The server will POST to this URL, so only real push services are accepted (see push.endpoint_error).
        why = push.endpoint_error(body.endpoint)
        if why:
            raise HTTPException(422, why)
        with db.tx(conn):
            owner = conn.execute("SELECT user_id FROM push_subs WHERE endpoint = ?", (body.endpoint,)).fetchone()
            if owner is not None and owner[0] != user["id"]:
                raise HTTPException(409, "endpoint already registered")  # never move someone else's subscription
            conn.execute(
                """INSERT INTO push_subs (endpoint, user_id, p256dh, auth, created_at, app, token_hash)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(endpoint) DO UPDATE SET
                   p256dh = excluded.p256dh, auth = excluded.auth, app = COALESCE(excluded.app, app),
                   token_hash = excluded.token_hash
                   WHERE push_subs.user_id = excluded.user_id""",
                (body.endpoint, user["id"], body.keys.p256dh, body.keys.auth, db.now_ms(),
                 body.app if body.app in push.APPS else None, db.token_hash(token)),
            )
            # At most MAX_SUBS_PER_USER per user: the oldest go.
            conn.execute(
                """DELETE FROM push_subs WHERE user_id = ? AND endpoint NOT IN
                   (SELECT endpoint FROM push_subs WHERE user_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?)""",
                (user["id"], user["id"], push.MAX_SUBS_PER_USER),
            )
        return {}

    @router.delete("/api/push/subscribe")
    def push_unsubscribe(
        body: PushUnsubBody, user=Depends(get_user), conn: sqlite3.Connection = Depends(get_conn)
    ):
        with db.tx(conn):
            conn.execute(
                "DELETE FROM push_subs WHERE endpoint = ? AND user_id = ?", (body.endpoint, user["id"])
            )
        return {}

    # --- reset page and client error log ------------------------------------

    @router.get("/reset", include_in_schema=False)
    def reset(request: Request):
        vary = {"Vary": "Sec-Fetch-Site, Sec-Fetch-Dest", "Cache-Control": "no-store"}
        if not reset_allowed(request.headers):
            return HTMLResponse(CONFIRM_PAGE, headers=vary)
        return HTMLResponse(
            RESET_PAGE, headers={"Clear-Site-Data": '"cache", "storage"', "Content-Security-Policy": RESET_CSP, **vary}
        )

    def _log_auth(authorization: str | None, public: bool, ip: str | None) -> None:
        if not public:
            return
        conn = db.connect(db_path)
        try:
            scheme, _, token = (authorization or "").partition(" ")
            if not (scheme.lower() == "bearer" and token and db.user_for_token(conn, token.strip(), True, ip)):
                raise HTTPException(401, "not authenticated")
        finally:
            conn.close()

    @router.post("/api/client-log")
    async def client_log(request: Request, authorization: str | None = Header(None)):
        if not log_limit.allow(request.client.host if request.client else "?"):
            raise HTTPException(429, "too many requests", headers={"Retry-After": "60"})
        # Anyone on the internet could fill the log, so there a signed-in device is needed.
        await run_in_threadpool(_log_auth, authorization, is_public(request), client_ip(request))
        raw = await request.body()
        if len(raw) > 8192:
            raise HTTPException(413, "too large")
        try:
            data = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "bad json") from None
        if not isinstance(data, dict):
            raise HTTPException(400, "bad json")
        log.warning("client error: %s", json.dumps(data, ensure_ascii=False)[:8192])
        return {"ok": True}

    return router


def serve_file(web_root: Path, path: str, app_dirs: tuple[str, ...]):
    """A file of the web apps; unknown paths below an app's folder get that app's shell."""
    root = web_root.resolve()
    if path == "api" or path.startswith("api/"):
        raise HTTPException(404, "not found")
    if "tests" in path.split("/"):  # dev files are not served
        raise HTTPException(404, "not found")
    target = (root / path).resolve()
    if not (target.is_file() and root in target.parents):
        # Unknown paths fall back to the shell of the app they belong to.
        for app_dir in app_dirs:
            if path == app_dir:
                return RedirectResponse(f"/{app_dir}/", status_code=307)
        shell = next((d for d in app_dirs if path.startswith(d + "/")), None)
        if not shell:
            raise HTTPException(404, "not found")
        target = root / shell / "index.html"
        if not target.is_file():
            raise HTTPException(404, "not found")
    return FileResponse(
        target,
        media_type=MIME.get(target.suffix),
        headers=NO_CACHE,  # always revalidate: mixed old/new modules break boot
    )
