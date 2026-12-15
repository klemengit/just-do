"""Mirror of source calendars: fetch occurrences over a window and upsert them as events."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta

import httpx

from .. import db
from . import config, db as cdb, netguard, providers

log = logging.getLogger(__name__)

CONTENT_FIELDS = (
    "title", "all_day", "start", "end", "tz", "location", "notes", "url", "meeting_url", "attendees",
    "series_id", "occurrence_start",
)


def window(now: datetime | None = None) -> tuple[datetime, datetime]:
    today = (now or datetime.now(UTC)).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=config.WINDOW_PAST_DAYS), today + timedelta(days=config.WINDOW_FUTURE_DAYS)


def _norm(ev: dict) -> dict:
    """An event from a provider as the stored column values."""
    atts = ev.get("attendees")
    return {
        "title": (ev.get("title") or "(no title)"),
        "all_day": int(bool(ev.get("all_day"))),
        "dt_start": ev["start"],
        "dt_end": ev.get("end") or ev["start"],
        "tz": ev.get("tz"),
        "location": ev.get("location") or "",
        "notes": ev.get("notes") or "",
        "url": ev.get("url"),
        "meeting_url": ev.get("meeting_url"),
        "attendees": json.dumps(atts) if atts else None,
        "series_id": ev.get("series_id"),
        "occurrence_start": ev.get("occurrence_start"),
    }


def apply_fetched(
    conn: sqlite3.Connection, cal_id: str, owner: int, events: list[dict], win_start: datetime, win_end: datetime
) -> dict:
    """Upsert fetched occurrences of one calendar and soft-delete vanished ones in the window.

    Rev is bumped only when the content changed. A fetched event matches a row by id
    (`<cal_id>:<ext_id>`) or by `ext_id` (events created here have a client id). Rows with
    a pending write (`push`) are left alone: they are neither overwritten nor deleted.
    Returns counts.
    """
    stats = {"added": 0, "changed": 0, "deleted": 0}
    seen: set[str] = set()
    now = db.now_ms()
    with db.tx(conn):
        for ev in events:
            eid = f"{cal_id}:{ev['ext_id']}"
            new = _norm(ev)
            ref = {"ext_id": ev["ext_id"], "remote": json.dumps(ev["remote"]) if ev.get("remote") else None}
            row = conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone() or conn.execute(
                "SELECT * FROM events WHERE calendar_id = ? AND ext_id = ?", (cal_id, ev["ext_id"])
            ).fetchone()
            if row is not None:
                eid = row["id"]
            seen.add(eid)
            if row is not None and row["push"] is not None:
                continue  # our unpushed change wins until it is pushed
            if row is None:
                cols = ["id", "calendar_id", "created_by", "rev", *new, *ref]
                conn.execute(
                    f"INSERT INTO events ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    (eid, cal_id, owner, db.bump_rev(conn), *new.values(), *ref.values()),
                )
                stats["added"] += 1
            elif row["deleted"] or any(row[k] != v for k, v in new.items()):
                cols = ", ".join(f"{k} = ?" for k in (*new, *ref))
                conn.execute(
                    f"UPDATE events SET {cols}, deleted = 0, deleted_at = NULL, push_error = NULL, rev = ? WHERE id = ?",
                    (*new.values(), *ref.values(), db.bump_rev(conn), eid),
                )
                stats["changed"] += 1
            elif any(row[k] != v for k, v in ref.items()):
                conn.execute("UPDATE events SET ext_id = ?, remote = ? WHERE id = ?", (*ref.values(), eid))
        lo, hi = win_start.strftime("%Y-%m-%d"), win_end.strftime("%Y-%m-%d")
        for r in conn.execute(
            "SELECT id, dt_start FROM events WHERE calendar_id = ? AND deleted = 0 AND push IS NULL", (cal_id,)
        ).fetchall():
            if r["id"] not in seen and lo <= r["dt_start"][:10] < hi:
                conn.execute(
                    "UPDATE events SET deleted = 1, deleted_at = ?, rev = ? WHERE id = ?", (now, db.bump_rev(conn), r["id"])
                )
                stats["deleted"] += 1
    return stats


def calendar_writable(kind: str, creds: dict, remote: dict) -> bool:
    """Google calendars with accessRole owner/writer and a write scope; CalDAV unless the server says read-only."""
    if kind not in providers.WRITE_KINDS or not remote.get("writable"):
        return False
    return kind != "google" or providers.google.can_write(creds)


def update_writable(conn: sqlite3.Connection, kind: str, creds: dict, remote: list[dict]) -> None:
    """Set `writable` of the selected calendars of a source (bumps those that change)."""
    for c in remote:
        if not c.get("selected") or not c.get("calendar_id"):
            continue
        w = int(calendar_writable(kind, creds, c))
        row = conn.execute("SELECT writable FROM calendars WHERE id = ?", (c["calendar_id"],)).fetchone()
        if row is not None and row["writable"] != w:
            conn.execute("UPDATE calendars SET writable = ? WHERE id = ?", (w, c["calendar_id"]))
            cdb.bump_calendar(conn, c["calendar_id"])


def retry_failed(conn: sqlite3.Connection, source_id: str) -> None:
    """Give events whose push failed for good another try (after a reconnect)."""
    rows = conn.execute(
        """SELECT e.id FROM events e JOIN calendars c ON c.id = e.calendar_id
           WHERE c.source_id = ? AND e.push IS NOT NULL AND e.push_error IS NOT NULL""",
        (source_id,),
    ).fetchall()
    for (eid,) in rows:
        conn.execute(
            "UPDATE events SET push_error = NULL, push_tries = 0, push_next = 0, rev = ? WHERE id = ?",
            (db.bump_rev(conn), eid),
        )


def _merge_remote(old: list[dict], found: list[dict]) -> list[dict]:
    """Refresh names and colours, add new remote calendars (unselected), drop vanished unselected ones."""
    by_id = {c["remote_id"]: c for c in old}
    out = []
    for f in found:
        c = by_id.pop(f["remote_id"], None)
        if c is None:
            c = {"remote_id": f["remote_id"], "selected": False, "calendar_id": None}
        c["name"], c["color"] = f.get("name") or c.get("name") or "Calendar", f.get("color") or c.get("color")
        if "writable" in f:
            c["writable"] = bool(f["writable"])
        out.append(c)
    out += [c for c in by_id.values() if c.get("selected")]
    return out


def _load(conn, source_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM cal_sources WHERE id = ?", (source_id,)).fetchone()


def _set_status(db_path, source_id: str, status: str, error: str | None, creds: dict | None = None, remote=None) -> None:
    conn = db.connect(db_path)
    try:
        with db.tx(conn):
            sets, args = ["status = ?", "error = ?"], [status, error]
            if status == "ok":
                sets.append("last_sync = ?")
                args.append(db.now_ms())
            if creds is not None:
                sets.append("creds = ?")
                args.append(json.dumps(creds))
            if remote is not None:
                sets.append("remote_cals = ?")
                args.append(json.dumps(remote))
            conn.execute(f"UPDATE cal_sources SET {', '.join(sets)} WHERE id = ?", (*args, source_id))
            if creds is not None or remote is not None:
                row = _load(conn, source_id)
                update_writable(conn, row["kind"], json.loads(row["creds"]), json.loads(row["remote_cals"]))
    finally:
        conn.close()


def _apply(db_path, cal_id: str, owner: int, events, lo, hi) -> dict:
    conn = db.connect(db_path)
    try:
        return apply_fetched(conn, cal_id, owner, events, lo, hi)
    finally:
        conn.close()


def _read(db_path, source_id: str):
    conn = db.connect(db_path)
    try:
        row = _load(conn, source_id)
        return None if row is None else dict(row)
    finally:
        conn.close()


async def mirror_source(db_path, source_id: str, client: httpx.AsyncClient, rediscover: bool = False) -> None:
    """Refresh one source: tokens, optionally the calendar list, then every selected calendar.

    Failures are recorded on the source (status and error); old events stay.
    """
    src = await asyncio.to_thread(_read, db_path, source_id)
    if src is None:
        return
    kind, creds, remote = src["kind"], json.loads(src["creds"]), json.loads(src["remote_cals"])
    cfg = config.provider_cfg(kind)
    status, error = "ok", None
    try:
        creds, changed = await providers.ensure_fresh(kind, creds, cfg, client)
        if changed:
            await asyncio.to_thread(_set_status, db_path, source_id, src["status"], src["error"], creds)
        if kind == "google" and creds.get("scope") is None and not creds.get("no_write"):
            scope = await providers.load_scope(kind, creds, client)
            if scope:
                creds = {**creds, "scope": scope}
                await asyncio.to_thread(_set_status, db_path, source_id, src["status"], src["error"], creds)
        if kind in providers.WRITE_KINDS and any(c.get("selected") and "writable" not in c for c in remote):
            rediscover = True  # calendars selected before writing existed: learn whether they are writable
        if rediscover:
            remote = _merge_remote(remote, await providers.discover(kind, creds, client))
            await asyncio.to_thread(_set_status, db_path, source_id, src["status"], src["error"], None, remote)
        lo, hi = window()
        for c in remote:
            if not c.get("selected") or not c.get("calendar_id"):
                continue
            try:
                events = await providers.fetch(kind, creds, c["remote_id"], lo, hi, client)
                await asyncio.to_thread(_apply, db_path, c["calendar_id"], src["user_id"], events, lo, hi)
            except providers.ReauthRequired:
                raise
            except providers.ProviderError as e:
                status, error = "error", f"{c.get('name') or c['remote_id']}: {e}"
    except providers.ReauthRequired as e:
        status, error = "reauth", str(e) or "sign in again"
    except providers.ProviderError as e:
        status, error = "error", str(e)
    except Exception as e:  # noqa: BLE001
        log.exception("calendar mirror failed for %s", source_id)
        status, error = "error", f"{type(e).__name__}: {e}"
    await asyncio.to_thread(_set_status, db_path, source_id, status, error)


async def mirror_all(db_path, client: httpx.AsyncClient) -> None:
    def ids():
        conn = db.connect(db_path)
        try:
            return [r[0] for r in conn.execute("SELECT id FROM cal_sources ORDER BY id")]
        finally:
            conn.close()

    sem = asyncio.Semaphore(4)  # a slow source delays only itself

    async def one(sid):
        async with sem:
            try:
                await mirror_source(db_path, sid, client)
            except Exception:  # noqa: BLE001
                log.exception("calendar mirror failed for %s", sid)

    await asyncio.gather(*(one(sid) for sid in await asyncio.to_thread(ids)))


def purge_once(db_path) -> None:
    conn = db.connect(db_path)
    try:
        cdb.purge_deleted(conn)
        with db.tx(conn):
            conn.execute("DELETE FROM cal_oauth_states WHERE created_at < ?", (db.now_ms() - 3600_000,))
    finally:
        conn.close()


async def mirror_loop(db_path) -> None:
    """Refresh all sources at startup and then every CAL_REFRESH_MIN minutes (0 turns the loop off)."""
    minutes = config.refresh_minutes()
    if minutes <= 0:
        return
    async with new_client() as client:
        while True:
            try:
                await mirror_all(db_path, client)
            except Exception:  # noqa: BLE001
                log.exception("calendar mirror loop failed")
            await asyncio.sleep(minutes * 60)


def new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30, follow_redirects=True, transport=netguard.GuardedTransport())


def blocked_reason(client: httpx.AsyncClient) -> str | None:
    """Why the guard refused a request on this client, if it did."""
    return getattr(getattr(client, "_transport", None), "blocked", None)


def new_id() -> str:
    return str(uuid.uuid4())
