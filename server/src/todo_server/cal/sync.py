"""POST /api/cal/sync: applying client changes (per-field LWW, shared with the todo sync) and pulling."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .. import db, repeat as repeat_mod, sync as todo_sync
from . import db as cdb
from .providers import WRITE_KINDS
from .providers.common import time_shift, time_span

CALENDAR_FIELDS = {"name", "color", "deleted"}
VIEW_FIELDS = ("hidden", "my_color", "muted")
EVENT_FIELDS = {
    "calendar_id", "title", "all_day", "start", "end", "tz", "location", "notes", "url", "meeting_url",
    "attendees", "repeat", "repeat_until", "exdates", "deleted", "reminder", "reminder_via",
    "series_id", "occurrence_start", "scope", "move_from",
}
# Which occurrences of a repeating series a change is for (Google Calendar's "This event",
# "This and following events", "All events"). Not stored: it only steers the provider write.
SCOPES = ("one", "following", "all")
DEFAULT_COLOR = "#3b82f6"
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

# Maps an event field to its column.
_COL = {"start": "dt_start", "end": "dt_end"}


_is_date = todo_sync.is_date


def _opt_str(v):
    if v is not None and not isinstance(v, str):
        raise ValueError
    return v


def _clean_field(name: str, v):
    if name in ("deleted", "all_day", "hidden", "muted"):
        if not isinstance(v, bool):
            raise ValueError
        return int(v)
    if name == "color":
        if not (isinstance(v, str) and _COLOR.match(v)):
            raise ValueError
        return v.lower()
    if name == "my_color":
        if v is not None and not (isinstance(v, str) and _COLOR.match(v)):
            raise ValueError
        return v.lower() if v else None
    if name in ("name", "title"):
        if not isinstance(v, str):
            raise ValueError
        return v.strip()
    if name in ("location", "notes"):
        if not isinstance(v, str):
            raise ValueError
        return v
    if name in ("calendar_id", "move_from"):
        if not isinstance(v, str) or not v:
            raise ValueError
        return v
    if name == "tz":
        v = _opt_str(v)
        if v is not None:
            try:
                ZoneInfo(v)
            except (ValueError, OSError, KeyError):  # ZoneInfoNotFoundError is a KeyError
                return None  # an old client's odd zone name: keep the event, drop the zone
        return v
    if name in ("url", "meeting_url"):
        return _opt_str(v)
    if name == "series_id":
        return _opt_str(v) or None
    if name == "occurrence_start":
        if v is None:
            return None
        return _clean_field("start", v)
    if name == "scope":
        if v not in SCOPES:
            raise ValueError
        return v
    if name in ("start", "end"):
        if not isinstance(v, str):
            raise ValueError
        if _is_date(v):
            return v
        if _UTC.match(v):
            if not todo_sync.is_utc_stamp(v):
                raise ValueError  # T25:00:00Z has the right shape and is not a time
            return v
        dt = datetime.fromisoformat(v)  # ValueError if malformed
        if dt.tzinfo is None:
            raise ValueError
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if name == "reminder":
        if v is not None and not (todo_sync._is_int(v) and -1 <= v <= 7 * 1440):
            raise ValueError
        return v
    if name == "reminder_via":
        if v not in (None, "push", "email", "both"):
            raise ValueError
        return v
    if name == "repeat":
        if v is not None:
            repeat_mod.validate(v)
        return v
    if name == "repeat_until":
        if v is not None and not _is_date(v):
            raise ValueError
        return v
    if name == "exdates":
        if v is None:
            return None
        if not isinstance(v, list) or not all(_is_date(d) for d in v):
            raise ValueError
        return json.dumps(sorted(set(v))) if v else None
    if name == "attendees":
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError
        out = []
        for a in v:
            if not isinstance(a, dict) or not isinstance(a.get("email"), str):
                raise ValueError
            out.append({"email": a["email"], "name": _opt_str(a.get("name")), "status": _opt_str(a.get("status"))})
        return json.dumps(out) if out else None
    raise ValueError


def apply_change(conn: sqlite3.Connection, uid: int, ch) -> str | None:
    """Apply one change. Returns None on success or a rejection reason."""
    if not isinstance(ch, dict):
        return "malformed change"
    entity, rid, ts, fields = ch.get("entity"), ch.get("id"), ch.get("ts"), ch.get("fields")
    if entity not in ("calendar", "event", "cal_view") or not isinstance(rid, str) or not rid:
        return "malformed change"
    if not todo_sync._is_int(ts) or not isinstance(fields, dict):
        return "malformed change"
    allowed = {"calendar": CALENDAR_FIELDS, "event": EVENT_FIELDS, "cal_view": set(VIEW_FIELDS)}[entity]
    clean = {}
    for k, v in fields.items():
        if k not in allowed:
            continue  # rev, kind, writable, members, source fields, unknown: ignored
        try:
            clean[k] = _clean_field(k, v)
        except (ValueError, OverflowError):
            return f"invalid value for {k}"
    if entity == "calendar":
        return _apply_calendar(conn, uid, rid, ts, clean)
    if entity == "cal_view":
        return _apply_view(conn, uid, rid, ts, clean)
    return _apply_event(conn, uid, rid, ts, clean)


def _apply_calendar(conn, uid, rid, ts, clean) -> str | None:
    row = conn.execute("SELECT * FROM calendars WHERE id = ?", (rid,)).fetchone()
    if row is None:
        if not clean.get("name"):
            return "name required"
        conn.execute(
            """INSERT INTO calendars (id, name, color, kind, writable, owner, deleted, deleted_at, rev, field_ts)
               VALUES (?,?,?,'local',1,?,?,?,?,?)""",
            (
                rid,
                clean["name"],
                clean.get("color", DEFAULT_COLOR),
                uid,
                clean.get("deleted", 0),
                ts if clean.get("deleted") else None,
                db.bump_rev(conn),
                json.dumps({_COL.get(k, k): ts for k in clean}),
            ),
        )
        cdb.add_member(conn, rid, uid)
        return None
    if not cdb.is_member(conn, rid, uid):
        return "not a member"
    if "name" in clean and not clean["name"]:
        return "invalid value for name"
    if clean.get("deleted") and row["kind"] != "local" and row["owner"] != uid:
        # Not the owner of a source calendar: "deleting" it is leaving it.
        conn.execute("DELETE FROM cal_members WHERE calendar_id = ? AND user_id = ?", (rid, uid))
        cdb.bump_calendar(conn, rid)
        return None
    todo_sync._lww(conn, "calendars", row, ts, clean)
    if clean.get("deleted") and row["kind"] != "local" and row["source_id"]:
        _deselect_remote(conn, row["source_id"], rid)
    return None


def _deselect_remote(conn, source_id: str, cal_id: str) -> None:
    src = conn.execute("SELECT remote_cals FROM cal_sources WHERE id = ?", (source_id,)).fetchone()
    if src is None:
        return
    cals = json.loads(src["remote_cals"])
    for c in cals:
        if c.get("calendar_id") == cal_id:
            c["selected"], c["calendar_id"] = False, None
    conn.execute("UPDATE cal_sources SET remote_cals = ? WHERE id = ?", (json.dumps(cals), source_id))


def _apply_view(conn, uid, rid, ts, clean) -> str | None:
    m = cdb.member_row(conn, rid, uid)
    if m is None:
        return "not a member"
    fts = json.loads(m["view_ts"])
    updates, changed = {}, False
    for k in VIEW_FIELDS:
        if k in clean and ts >= fts.get(k, -1):
            changed |= m[k] != clean[k] or fts.get(k) != ts
            updates[k] = clean[k]
            fts[k] = ts
    if not changed:
        return None
    cols = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE cal_members SET {cols}, view_ts = ? WHERE calendar_id = ? AND user_id = ?",
        (*updates.values(), json.dumps(fts), rid, uid),
    )
    conn.execute("UPDATE calendars SET rev = ? WHERE id = ?", (db.bump_rev(conn), rid))
    return None


def _writable_member(conn, cal_id: str, uid: int) -> str | None:
    cal = conn.execute("SELECT writable, kind FROM calendars WHERE id = ?", (cal_id,)).fetchone()
    if cal is None or not cdb.is_member(conn, cal_id, uid):
        return "not a member"
    if not cal["writable"] or (cal["kind"] != "local" and cal["kind"] not in WRITE_KINDS):
        return "calendar is not writable"
    return None


def _kind(conn, cal_id: str) -> str:
    row = conn.execute("SELECT kind FROM calendars WHERE id = ?", (cal_id,)).fetchone()
    return row["kind"] if row else "local"


# Rejections for events of Google/CalDAV calendars (v1 limits, see CALENDAR.md).
NO_REMOTE_REPEAT = "repeating events can't be made in this calendar here yet"
NO_REMOTE_MOVE = "events can't be moved between calendars of different accounts"
NO_OCCURRENCE_MOVE = "a repeating event moves as a whole series: change the calendar of all events"
NO_GUEST_MOVE = "events with guests can't move to another account"
NO_SERIES_MOVE = "repeating events can't move to another account"


def new_ext_id(kind: str, rid: str) -> str:
    """The provider id we give a new event: Google ids are base32hex (0-9a-v), CalDAV takes the UID as is."""
    if kind == "google":
        ext = re.sub(r"[^0-9a-v]", "", rid.lower())
        return ext if len(ext) >= 5 else uuid.uuid4().hex
    return rid


def _mark_push(conn, eid: str, op: str | None) -> None:
    """Queue (or with None: drop) the provider write of a remote event; a new change clears an old error."""
    conn.execute(
        "UPDATE events SET push = ?, push_error = NULL, push_tries = 0, push_next = 0 WHERE id = ?", (op, eid)
    )


def _remote_event_change(conn, row, ts, clean, scope=None) -> str | None:
    """Apply a change to an event of a Google/CalDAV calendar and queue its push.

    `reminder` and `reminder_via` are ours alone: stored but never pushed, and they may change on any occurrence.
    """
    local = {k: v for k, v in clean.items() if k in ("reminder", "reminder_via")}
    if not local:
        return _remote_event_push(conn, row, ts, clean, scope)
    rest = {k: v for k, v in clean.items() if k not in local}
    if rest:
        err = _remote_event_push(conn, row, ts, rest, scope)
        if err:
            return err
        row = conn.execute("SELECT * FROM events WHERE id = ?", (row["id"],)).fetchone()
    todo_sync._lww(conn, "events", row, ts, local)
    return None


def _check_move(conn, row, dest: str, scope) -> str | None:
    """A Google event may move to another calendar of the same Google account (writable: checked by the caller)."""
    cals = [conn.execute("SELECT kind, source_id FROM calendars WHERE id = ?", (c,)).fetchone() for c in (row["calendar_id"], dest)]
    if any(c is None or c["kind"] != "google" for c in cals) or cals[0]["source_id"] != cals[1]["source_id"]:
        return NO_REMOTE_MOVE
    if row["series_id"] and scope != "all":
        return NO_OCCURRENCE_MOVE
    return None


def _note_move(conn, row, dest: str) -> None:
    """Remember in `remote` which Google calendar the event still sits in (`from_cal`); the push moves it from there."""
    new = conn.execute("SELECT calendar_id, remote FROM events WHERE id = ?", (row["id"],)).fetchone()
    if new is None or new["calendar_id"] != dest or not new["remote"]:
        return  # older than what we have, or not on Google yet (its create goes to the new calendar)
    remote = json.loads(new["remote"])
    origin = remote.get("from_cal") or conn.execute(
        "SELECT remote_id FROM calendars WHERE id = ?", (row["calendar_id"],)).fetchone()["remote_id"]
    if origin == conn.execute("SELECT remote_id FROM calendars WHERE id = ?", (dest,)).fetchone()["remote_id"]:
        remote.pop("from_cal", None)  # moved back before the push: nothing to move
    else:
        remote["from_cal"] = origin
    conn.execute("UPDATE events SET remote = ? WHERE id = ?", (json.dumps(remote), row["id"]))


def _remote_event_push(conn, row, ts, clean, scope=None) -> str | None:
    dest = clean.get("calendar_id")
    if dest is None or dest == row["calendar_id"]:
        return _remote_event_edit(conn, row, ts, clean, scope)
    err = _check_move(conn, row, dest, scope)
    if err:
        return err
    err = _remote_event_edit(conn, row, ts, clean, scope)
    if not err:
        _note_move(conn, row, dest)
    return err


def _remote_event_edit(conn, row, ts, clean, scope=None) -> str | None:
    if row["series_id"]:
        return _remote_series_change(conn, row, ts, clean, scope or "one")
    if clean.get("repeat") or clean.get("exdates"):
        return NO_REMOTE_REPEAT
    clean = {k: v for k, v in clean.items() if k not in ("repeat", "repeat_until", "exdates")}
    todo_sync._lww(conn, "events", row, ts, {_COL.get(k, k): v for k, v in clean.items()})
    new = conn.execute("SELECT * FROM events WHERE id = ?", (row["id"],)).fetchone()
    if new["rev"] == row["rev"]:
        return None  # older than what we have: nothing to push
    if new["deleted"]:
        op = None if row["remote"] is None else "delete"  # never reached the provider: nothing to delete
    elif row["remote"] is None or (row["deleted"] and row["push"] is None):
        op = "create"  # not on the provider yet, or undoing a delete that was already pushed
    else:
        op = "update"
    _mark_push(conn, row["id"], op)
    return None


def _remote_series_change(conn, row, ts, clean, scope: str) -> str | None:
    """A change to an occurrence of a Google/CalDAV series, for that occurrence, it and the later ones, or all.

    The row changed by the user carries the provider write (`push`: update/delete for one occurrence,
    update_following/delete_following, update_all/delete_all). The other affected rows get the same
    change here, so every device shows it at once, and `push = 'series'`: the mirror leaves them alone
    until the provider write is done (push.py clears them then).
    """
    if clean.get("repeat") or clean.get("exdates"):
        return NO_REMOTE_REPEAT
    clean = {k: v for k, v in clean.items() if k not in ("repeat", "repeat_until", "exdates")}
    if not clean:
        return None
    cols = {_COL.get(k, k): v for k, v in clean.items()}
    todo_sync._lww(conn, "events", row, ts, cols)
    new = conn.execute("SELECT * FROM events WHERE id = ?", (row["id"],)).fetchone()
    if new["rev"] == row["rev"]:
        return None  # older than what we have: nothing to push
    deleting = bool(new["deleted"]) and not row["deleted"]
    if scope == "one" or (not deleting and new["deleted"]):
        _mark_push(conn, row["id"], "delete" if new["deleted"] else "update")
        return None
    others = conn.execute(
        "SELECT * FROM events WHERE calendar_id = ? AND series_id = ? AND id != ? AND deleted = 0",
        (row["calendar_id"], row["series_id"], row["id"]),
    ).fetchall()
    if scope == "following":
        others = [r for r in others if (r["occurrence_start"] or r["dt_start"]) > (row["occurrence_start"] or "")]
    if deleting:
        rest = {"deleted": 1}
    else:
        rest = {k: v for k, v in cols.items() if k not in ("dt_start", "dt_end", "all_day")}
    times = not deleting and ("dt_start" in cols or "dt_end" in cols) and new["all_day"] == row["all_day"]
    ad = bool(row["all_day"])
    delta = time_span(row["dt_start"], new["dt_start"], ad) if times else 0
    length = time_span(new["dt_start"], new["dt_end"], ad) if times else 0
    for r in others:
        f = dict(rest)
        if times and bool(r["all_day"]) == ad:
            f["dt_start"] = time_shift(r["dt_start"], delta, ad)
            f["dt_end"] = time_shift(f["dt_start"], length, ad)
        if f:
            todo_sync._lww(conn, "events", r, ts, f)
        if r["push"] is None:
            _mark_push(conn, r["id"], "series")
    _mark_push(conn, row["id"], ("delete_" if deleting else "update_") + scope)
    return None


def _check_move_from(conn, uid, rid, src_id, clean) -> str | None:
    """A new event may replace `src_id` (a move to another account): the caller must be able to change the
    original, which must be a single event without guests, not moving already."""
    src = conn.execute("SELECT * FROM events WHERE id = ?", (src_id,)).fetchone()
    if src is None or src["deleted"] or src_id == rid or src["calendar_id"] == clean["calendar_id"]:
        return "invalid value for move_from"
    err = _writable_member(conn, src["calendar_id"], uid)
    if err:
        return err
    if src["attendees"]:
        return NO_GUEST_MOVE
    if src["repeat"] or src["series_id"] or clean.get("repeat") or clean.get("exdates"):
        return NO_SERIES_MOVE
    if conn.execute("SELECT 1 FROM events WHERE move_from = ? AND id != ? AND deleted = 0", (src_id, rid)).fetchone():
        return "the event is already being moved"
    return None


def finish_move(conn, new_id: str) -> None:
    """The copy `new_id` exists where it should (locally, or at its provider): delete the original, once.

    Called by the create and by push._done in the same transaction as the provider reply, so a crash
    leaves either "not done, push again" (the create is idempotent) or "done". A copy deleted meanwhile
    cancels the move. A delete queued for the original is pushed like any other (and retried).
    """
    new = conn.execute("SELECT move_from, deleted FROM events WHERE id = ?", (new_id,)).fetchone()
    if new is None or not new["move_from"]:
        return
    src = conn.execute("SELECT * FROM events WHERE id = ?", (new["move_from"],)).fetchone()
    conn.execute("UPDATE events SET move_from = NULL, rev = ? WHERE id = ?", (db.bump_rev(conn), new_id))
    if new["deleted"] or src is None or src["deleted"] or src["series_id"] or src["repeat"] or src["attendees"]:
        return
    ts = max(db.now_ms(), db.field_ts_of(src).get("deleted", 0) + 1)
    if _kind(conn, src["calendar_id"]) == "local":
        todo_sync._lww(conn, "events", src, ts, {"deleted": 1})
    else:
        _remote_event_edit(conn, src, ts, {"deleted": 1})


def _check_times(all_day: bool, start: str, end: str) -> str | None:
    if all_day != bool(_is_date(start)) or all_day != bool(_is_date(end)):
        return "invalid value for start"
    if end < start:
        return "invalid value for end"
    return None


def _apply_event(conn, uid, rid, ts, clean) -> str | None:
    scope = clean.pop("scope", None)
    move_from = clean.pop("move_from", None)  # only a create can carry it; a retry of the create ignores it
    row = conn.execute("SELECT * FROM events WHERE id = ?", (rid,)).fetchone()
    if row is None:
        for need in ("calendar_id", "title", "start", "end", "all_day"):
            if need not in clean:
                return "calendar_id, title, start, end and all_day required"
        if not clean["title"]:
            return "invalid value for title"
        err = _writable_member(conn, clean["calendar_id"], uid) or _check_times(
            bool(clean["all_day"]), clean["start"], clean["end"]
        )
        if not err and move_from and not clean.get("deleted"):
            err = _check_move_from(conn, uid, rid, move_from, clean)
        else:
            move_from = None
        if err:
            return err
        kind = _kind(conn, clean["calendar_id"])
        remote = kind != "local"
        if remote and (clean.get("repeat") or clean.get("exdates")):
            return NO_REMOTE_REPEAT
        ext_id = new_ext_id(kind, rid) if remote else None
        push = "create" if remote and not clean.get("deleted") else None
        # A local override of one occurrence: series_id = the series row, occurrence_start = its original start.
        series = (None, None) if remote else (clean.get("series_id"), clean.get("occurrence_start"))
        conn.execute(
            """INSERT INTO events (id, calendar_id, title, all_day, dt_start, dt_end, tz, location, notes, url, meeting_url,
                                   attendees, repeat, repeat_until, exdates, created_by, deleted, deleted_at, rev, field_ts,
                                   ext_id, push, series_id, occurrence_start)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rid, clean["calendar_id"], clean["title"], clean["all_day"], clean["start"], clean["end"],
                clean.get("tz"), clean.get("location", ""), clean.get("notes", ""), clean.get("url"),
                clean.get("meeting_url"), clean.get("attendees"), None if remote else clean.get("repeat"),
                None if remote else clean.get("repeat_until"),
                None if remote else clean.get("exdates"), uid, clean.get("deleted", 0),
                ts if clean.get("deleted") else None, db.bump_rev(conn), json.dumps({_COL.get(k, k): ts for k in clean}),
                ext_id, push, *series,
            ),
        )
        if clean.get("reminder") is not None:
            conn.execute("UPDATE events SET reminder = ? WHERE id = ?", (clean["reminder"], rid))
        if clean.get("reminder_via") is not None:
            conn.execute("UPDATE events SET reminder_via = ? WHERE id = ?", (clean["reminder_via"], rid))
        if move_from:
            conn.execute("UPDATE events SET move_from = ? WHERE id = ?", (move_from, rid))
            if not remote:  # a local copy exists at once: the original can go now
                finish_move(conn, rid)
        return None
    err = _writable_member(conn, row["calendar_id"], uid)
    if err:
        return err
    if "calendar_id" in clean and clean["calendar_id"] != row["calendar_id"]:
        err = _writable_member(conn, clean["calendar_id"], uid)
        if err:
            return err
    if "title" in clean and not clean["title"]:
        return "invalid value for title"
    if {"all_day", "start", "end"} & clean.keys():
        err = _check_times(
            bool(clean.get("all_day", row["all_day"])),
            clean.get("start", row["dt_start"]),
            clean.get("end", row["dt_end"]),
        )
        if err:
            return err
    if _kind(conn, row["calendar_id"]) != "local" or (
        "calendar_id" in clean and _kind(conn, clean["calendar_id"]) != "local"
    ):
        clean = {k: v for k, v in clean.items() if k not in ("series_id", "occurrence_start")}  # the provider's
        return _remote_event_change(conn, row, ts, clean, scope)
    todo_sync._lww(conn, "events", row, ts, {_COL.get(k, k): v for k, v in clean.items()})
    return None


def pull(conn: sqlite3.Connection, uid: int, since: int, public: bool = False) -> dict:
    cal_rows = conn.execute(
        """SELECT c.* FROM calendars c JOIN cal_members m ON m.calendar_id = c.id
           WHERE m.user_id = ? AND c.rev > ? ORDER BY c.rev""",
        (uid, since),
    ).fetchall()
    ev_rows = conn.execute(
        """SELECT e.* FROM events e JOIN cal_members m ON m.calendar_id = e.calendar_id
           WHERE m.user_id = ? AND e.rev > ? ORDER BY e.rev""",
        (uid, since),
    ).fetchall()
    return {
        "calendars": [cdb.calendar_json(conn, r, uid) for r in cal_rows],
        "events": [cdb.event_json(r) for r in ev_rows],
        "calendar_ids": [r[0] for r in conn.execute("SELECT calendar_id FROM cal_members WHERE user_id = ?", (uid,))],
        "users": db.visible_users(conn, uid, public),
    }
