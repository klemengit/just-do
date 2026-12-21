"""Push queued event changes of Google/CalDAV calendars to the provider (see CALENDAR.md, "Writing to Google and CalDAV").

`sync.apply_change` stores the change locally and sets `events.push` to the pending
operation. This loop sends it: create (with our own id, so a retry cannot duplicate),
update or delete with the stored ETag. On an ETag conflict the newer change wins:
the local field times against the remote last-modified time. Network errors, 5xx and
429 are retried with backoff; anything else, or too many retries, sets `push_error`,
which the client shows on the event. A new change to the event, or reconnecting
the account, tries again.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os

import httpx

from .. import db
from . import config, mirror, providers, sync as cal_sync

log = logging.getLogger(__name__)

BACKOFF_MS = 30_000
MAX_BACKOFF_MS = 3600_000
MAX_TRIES = 8
_lock = asyncio.Lock()


def interval_sec() -> float:
    """Seconds between queue checks (CAL_PUSH_SEC, default 5; 0 turns the loop off)."""
    try:
        return float(os.environ.get("CAL_PUSH_SEC") or 5)
    except ValueError:
        return 5.0


# --- database (run in a thread) ------------------------------------------------------


def _due(db_path, now: int, limit: int = 100) -> list[dict]:
    conn = db.connect(db_path)
    try:
        rows = conn.execute(
            """SELECT e.*, c.kind AS cal_kind, c.remote_id AS cal_remote, c.source_id AS cal_source
               FROM events e JOIN calendars c ON c.id = e.calendar_id
               WHERE e.push IS NOT NULL AND e.push != 'series' AND e.push_error IS NULL AND e.push_next <= ?
               ORDER BY e.push_next, e.rev LIMIT ?""",
            (now, limit),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _source(db_path, source_id: str | None) -> dict | None:
    if not source_id:
        return None
    conn = db.connect(db_path)
    try:
        row = conn.execute("SELECT * FROM cal_sources WHERE id = ?", (source_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _save_creds(db_path, source_id: str, creds: dict, status: str | None = None, error: str | None = None) -> None:
    conn = db.connect(db_path)
    try:
        with db.tx(conn):
            conn.execute("UPDATE cal_sources SET creds = ? WHERE id = ?", (json.dumps(creds), source_id))
            if status:
                conn.execute("UPDATE cal_sources SET status = ?, error = ? WHERE id = ?", (status, error, source_id))
            row = conn.execute("SELECT * FROM cal_sources WHERE id = ?", (source_id,)).fetchone()
            mirror.update_writable(conn, row["kind"], creds, json.loads(row["remote_cals"]))
    finally:
        conn.close()


def _release_series(conn, ev: dict) -> None:
    """Hand the rows held for a series write (`push = 'series'`) back to the mirror."""
    conn.execute(
        "UPDATE events SET push = NULL WHERE calendar_id = ? AND series_id = ? AND push = 'series'",
        (ev["calendar_id"], ev["series_id"]),
    )


def _done(db_path, ev: dict, remote: dict | None, series: bool = False) -> None:
    """The push went through (or was dropped for a newer remote change)."""
    conn = db.connect(db_path)
    try:
        with db.tx(conn):
            cur = conn.execute("SELECT rev, push, deleted FROM events WHERE id = ?", (ev["id"],)).fetchone()
            if cur is None:
                return
            rj = json.dumps(remote) if remote is not None else ev["remote"]
            if cur["rev"] == ev["rev"]:
                conn.execute(
                    "UPDATE events SET remote = ?, push = NULL, push_tries = 0, push_next = 0 WHERE id = ?",
                    (rj, ev["id"]),
                )
            else:  # changed again meanwhile: keep it queued; it now exists remotely
                op = cur["push"]
                cal = conn.execute("SELECT calendar_id FROM events WHERE id = ?", (ev["id"],)).fetchone()[0]
                if remote is not None and cal != ev["calendar_id"]:  # moved again: it sits where this push left it
                    remote = {**remote, "from_cal": ev["cal_remote"]}
                    rj = json.dumps(remote)
                if remote is not None and op == "create":
                    op = "update"
                elif remote is not None and op is None and cur["deleted"] and ev["push"] == "create":
                    op = "delete"  # deleted while its create was on the way: delete it there too
                conn.execute("UPDATE events SET remote = ?, push = ?, push_next = 0 WHERE id = ?", (rj, op, ev["id"]))
            if series:
                _release_series(conn, ev)
            if ev.get("move_from") and remote is not None and ev["push"] in ("create", "update"):
                cal_sync.finish_move(conn, ev["id"])  # the copy is at the provider: now the original may go
    finally:
        conn.close()


def _moved(db_path, ev: dict, remote: dict) -> None:
    """The Google move went through: keep the new ref now, so a retry of the rest does not move again."""
    conn = db.connect(db_path)
    try:
        with db.tx(conn):
            conn.execute("UPDATE events SET remote = ? WHERE id = ?", (json.dumps(remote), ev["id"]))
    finally:
        conn.close()


def _failed(db_path, ev: dict, error: str, retry: bool) -> None:
    """Back off and retry, or (permanent, or too many tries) set the error the client shows."""
    conn = db.connect(db_path)
    try:
        with db.tx(conn):
            cur = conn.execute("SELECT rev, push_tries FROM events WHERE id = ?", (ev["id"],)).fetchone()
            if cur is None:
                return
            tries = cur["push_tries"] + 1
            if cur["rev"] != ev["rev"]:  # changed meanwhile: try the new version soon
                conn.execute("UPDATE events SET push_next = 0 WHERE id = ?", (ev["id"],))
            elif retry and tries < MAX_TRIES:
                wait = min(BACKOFF_MS * 2 ** (tries - 1), MAX_BACKOFF_MS)
                conn.execute(
                    "UPDATE events SET push_tries = ?, push_next = ? WHERE id = ?", (tries, db.now_ms() + wait, ev["id"])
                )
            else:
                if ev.get("move_from"):
                    error = f"Move not finished, the original is kept. {error}"
                conn.execute(
                    "UPDATE events SET push_tries = ?, push_error = ?, rev = ? WHERE id = ?",
                    (tries, error[:300], db.bump_rev(conn), ev["id"]),
                )
                if ev["push"] in SERIES_OPS:
                    _release_series(conn, ev)
    finally:
        conn.close()


# --- pushing --------------------------------------------------------------------------


def _event(ev: dict) -> dict:
    return {
        "ext_id": ev["ext_id"], "title": ev["title"], "all_day": bool(ev["all_day"]), "start": ev["dt_start"],
        "end": ev["dt_end"], "tz": ev["tz"], "location": ev["location"], "notes": ev["notes"],
    }


SERIES_OPS = ("update_following", "update_all", "delete_following", "delete_all")


def _occurrence(ev: dict) -> dict:
    """The body of a write to an occurrence of a series: its original start, and the id a split-off series gets."""
    new_id = hashlib.sha1(f"{ev['id']}/{ev['rev']}".encode()).hexdigest()  # same on a retry: no duplicate
    return {**_event(ev), "occurrence_start": ev["occurrence_start"], "new_ext_id": new_id}


def _local_ms(ev: dict) -> int:
    """When the user last changed the event (newest field time)."""
    return max(json.loads(ev["field_ts"] or "{}").values(), default=0)


async def _push_event(db_path, kind: str, creds: dict, ev: dict, client, done_series: set) -> bool:
    """Send one queued change. Returns True when the source should be re-mirrored (remote won a conflict)."""
    op, cal = ev["push"], ev["cal_remote"]
    remote = json.loads(ev["remote"]) if ev["remote"] else None
    origin = remote.pop("from_cal", None) if remote else None
    if origin and op is not None and op.startswith("delete"):
        cal = origin  # deleted before the move was pushed: it still sits in the old calendar
    elif origin and remote is not None and origin != cal:
        # Moved to another calendar of the account: move it first, then write the other changes there.
        moved = await providers.move(kind, creds, origin, remote, cal, client)
        remote = remote if remote.get("series") else moved  # an occurrence keeps its own ref; the series moved
        await asyncio.to_thread(_moved, db_path, ev, remote)
    if ev["series_id"] and remote is not None:
        # One occurrence, it and the later ones, or the whole series (see sync._remote_series_change).
        series = op in SERIES_OPS
        key = (ev["calendar_id"], ev["series_id"], op)
        if series and key in done_series:
            await asyncio.to_thread(_done, db_path, ev, remote, True)
            return False
        body = _occurrence(ev)
        try:
            new = await providers.occurrence(kind, creds, cal, remote, body, op, client)
        except providers.Conflict as c:
            if c.updated_ms is not None and c.updated_ms > _local_ms(ev):
                await asyncio.to_thread(_done, db_path, ev, remote, series)  # remote is newer: the mirror brings it
                return True
            new = await providers.occurrence(kind, creds, cal, remote, body, op, client, force=True)
        if series:
            done_series.add(key)
        await asyncio.to_thread(_done, db_path, ev, new or remote, series)
        return series  # the series changed shape: fetch it again
    if op == "delete":
        if remote is None:
            await asyncio.to_thread(_done, db_path, ev, None)
            return False
        try:
            await providers.delete(kind, creds, cal, remote, client)
        except providers.Conflict as c:
            if c.updated_ms is not None and c.updated_ms > _local_ms(ev):
                await asyncio.to_thread(_done, db_path, ev, remote)  # remote is newer: keep it
                return True
            await providers.delete(kind, creds, cal, remote, client, force=True)
        await asyncio.to_thread(_done, db_path, ev, remote)
        return False
    body = _event(ev)
    if op == "create" or remote is None:
        new = await providers.create(kind, creds, cal, body, client)
        await asyncio.to_thread(_done, db_path, ev, new)
        return False
    try:
        new = await providers.update(kind, creds, cal, remote, body, client)
    except providers.Conflict as c:
        if c.updated_ms is not None and c.updated_ms > _local_ms(ev):
            await asyncio.to_thread(_done, db_path, ev, remote)  # remote is newer: the mirror brings it
            return True
        new = await providers.update(kind, creds, cal, remote, body, client, force=True)
    await asyncio.to_thread(_done, db_path, ev, new)
    return False


async def push_once(db_path, client: httpx.AsyncClient) -> int:
    """Send every due change once. Returns the number of events tried."""
    async with _lock:
        events = await asyncio.to_thread(_due, db_path, db.now_ms())
        by_source: dict[str | None, list[dict]] = {}
        for ev in events:
            by_source.setdefault(ev["cal_source"], []).append(ev)
        for sid, evs in by_source.items():
            await _push_source(db_path, sid, evs, client)
        return len(events)


async def _push_source(db_path, sid, evs: list[dict], client) -> None:
    src = await asyncio.to_thread(_source, db_path, sid)
    if src is None or src["kind"] not in providers.WRITE_KINDS:
        for ev in evs:
            await asyncio.to_thread(_failed, db_path, ev, "This calendar is no longer connected", False)
        return
    kind, creds = src["kind"], json.loads(src["creds"])
    try:
        creds, changed = await providers.ensure_fresh(kind, creds, config.provider_cfg(kind), client)
        if changed:
            await asyncio.to_thread(_save_creds, db_path, sid, creds)
    except providers.ReauthRequired as e:
        await asyncio.to_thread(_save_creds, db_path, sid, creds, "reauth", str(e))
        for ev in evs:
            await asyncio.to_thread(_failed, db_path, ev, str(e), False)
        return
    except providers.ProviderError as e:
        for ev in evs:
            await asyncio.to_thread(_failed, db_path, ev, str(e), True)
        return
    remirror, done_series = False, set()
    for ev in evs:
        try:
            remirror |= await _push_event(db_path, kind, creds, ev, client, done_series)
        except providers.WriteDenied as e:
            creds = {**creds, "no_write": True}
            await asyncio.to_thread(_save_creds, db_path, sid, creds)
            await asyncio.to_thread(_failed, db_path, ev, str(e), False)
        except providers.ReauthRequired as e:
            await asyncio.to_thread(_save_creds, db_path, sid, creds, "reauth", str(e))
            await asyncio.to_thread(_failed, db_path, ev, str(e), False)
        except (providers.Transient, providers.Conflict) as e:
            await asyncio.to_thread(_failed, db_path, ev, str(e), True)
        except providers.ProviderError as e:
            await asyncio.to_thread(_failed, db_path, ev, str(e), False)
        except Exception as e:  # noqa: BLE001
            log.exception("calendar push failed for event %s", ev["id"])
            await asyncio.to_thread(_failed, db_path, ev, f"{type(e).__name__}: {e}", True)
    if remirror:
        await mirror.mirror_source(db_path, sid, client)


async def push_loop(db_path) -> None:
    """Check the queue every CAL_PUSH_SEC seconds (0 turns the loop off)."""
    sec = interval_sec()
    if sec <= 0:
        return
    async with mirror.new_client() as client:
        while True:
            try:
                await push_once(db_path, client)
            except Exception:  # noqa: BLE001
                log.exception("calendar push loop failed")
            await asyncio.sleep(sec)
