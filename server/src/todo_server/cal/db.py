"""Calendar tables, serialisation and membership helpers (same database as the todo app)."""

from __future__ import annotations

import json
import sqlite3

from .. import db
from .providers import google

SCHEMA = """
CREATE TABLE IF NOT EXISTS calendars (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    color TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'local',
    source_id TEXT,
    remote_id TEXT,
    writable INTEGER NOT NULL DEFAULT 1,
    owner INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at INTEGER,
    rev INTEGER NOT NULL,
    field_ts TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS calendars_rev ON calendars(rev);

CREATE TABLE IF NOT EXISTS cal_members (
    calendar_id TEXT NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    hidden INTEGER NOT NULL DEFAULT 0,
    my_color TEXT,
    view_ts TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (calendar_id, user_id)
);
CREATE INDEX IF NOT EXISTS cal_members_user ON cal_members(user_id);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    calendar_id TEXT NOT NULL REFERENCES calendars(id),
    title TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    dt_start TEXT NOT NULL,
    dt_end TEXT NOT NULL,
    tz TEXT,
    location TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    url TEXT,
    meeting_url TEXT,
    attendees TEXT,
    repeat TEXT,
    repeat_until TEXT,
    exdates TEXT,
    series_id TEXT,
    occurrence_start TEXT,
    created_by INTEGER,
    deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at INTEGER,
    rev INTEGER NOT NULL,
    field_ts TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_rev ON events(rev);
CREATE INDEX IF NOT EXISTS events_cal ON events(calendar_id);

CREATE TABLE IF NOT EXISTS cal_sources (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok',
    error TEXT,
    last_sync INTEGER,
    creds TEXT NOT NULL DEFAULT '{}',
    remote_cals TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS cal_sources_user ON cal_sources(user_id);

-- Reminder settings of one user (no row = defaults, see reminders.DEFAULTS).
CREATE TABLE IF NOT EXISTS cal_reminder_settings (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL DEFAULT 1,
    lead_min INTEGER NOT NULL DEFAULT 10,
    all_day_min INTEGER NOT NULL DEFAULT 540
);

-- One row per reminder already sent: occ = start of the occurrence ("YYYY-MM-DD" or UTC instant).
CREATE TABLE IF NOT EXISTS cal_reminders_sent (
    user_id INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    occ TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, event_id, occ)
);

CREATE TABLE IF NOT EXISTS cal_oauth_states (
    state TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""

# Columns added after the first calendar release: (table, column, type).
# Writing to Google/CalDAV: ext_id = provider event id (Google id, CalDAV UID or UID@occurrence),
# remote = JSON ref for writes ({id, etag, series} or {uid, href, etag}), push = pending write
# ("create"|"update"|"delete") not yet on the provider, push_error = why the last try failed for good,
# push_tries / push_next = retry backoff (ms).
MIGRATIONS: list[tuple[str, str, str]] = [
    ("events", "ext_id", "TEXT"),
    ("events", "remote", "TEXT"),
    ("events", "push", "TEXT"),
    ("events", "push_error", "TEXT"),
    ("events", "push_tries", "INTEGER NOT NULL DEFAULT 0"),
    ("events", "push_next", "INTEGER NOT NULL DEFAULT 0"),
    # reminder: NULL = calendar default, -1 = none, N >= 0 = minutes before. Local only (never pushed).
    ("events", "reminder", "INTEGER"),
    # reminder_via: NULL = account settings, else "push" | "email" | "both". Local only (never pushed).
    ("events", "reminder_via", "TEXT"),
    # muted: this member gets no reminders for the calendar.
    ("cal_members", "muted", "INTEGER NOT NULL DEFAULT 0"),
    # Reminder delivery channels of a user: push (default on) and email (default off).
    ("cal_reminder_settings", "push", "INTEGER NOT NULL DEFAULT 1"),
    ("cal_reminder_settings", "email", "INTEGER NOT NULL DEFAULT 0"),
    # Snooze: when (ms) to send this reminder once more; NULL = not snoozed.
    ("cal_reminders_sent", "snooze_until", "INTEGER"),
    # create_in: ICS sources only. NULL = read-only feed, "outlook" = new events open in Outlook on the web.
    ("cal_sources", "create_in", "TEXT"),
    # move_from: id of the event this one replaces in a move to another account (see sync.finish_move);
    # set until the copy exists at its provider, then NULL.
    ("events", "move_from", "TEXT"),
]
CREATE_IN = ("outlook",)
INDEXES = """
CREATE INDEX IF NOT EXISTS events_ext ON events(calendar_id, ext_id);
CREATE INDEX IF NOT EXISTS events_push ON events(push) WHERE push IS NOT NULL;
"""

EVENT_COLUMNS = {
    "title": "title",
    "all_day": "all_day",
    "start": "dt_start",
    "end": "dt_end",
    "tz": "tz",
    "location": "location",
    "notes": "notes",
    "url": "url",
    "meeting_url": "meeting_url",
    "attendees": "attendees",
    "series_id": "series_id",
    "occurrence_start": "occurrence_start",
}


def init(path) -> None:
    """Create the calendar tables (call after db.init_db)."""
    conn = db.connect(path)
    try:
        conn.executescript(SCHEMA)
        for table, col, typ in MIGRATIONS:
            if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        conn.executescript(INDEXES)
    finally:
        conn.close()


def purge_deleted(conn: sqlite3.Connection, now: int | None = None) -> tuple[int, int]:
    """Remove events and calendars deleted more than db.TRASH_MS ago. Returns (events, calendars)."""
    cutoff = (db.now_ms() if now is None else now) - db.TRASH_MS
    with db.tx(conn):
        old = [r[0] for r in conn.execute("SELECT id FROM calendars WHERE deleted = 1 AND deleted_at < ?", (cutoff,))]
        n_events = 0
        for cid in old:
            n_events += conn.execute("DELETE FROM events WHERE calendar_id = ?", (cid,)).rowcount
            conn.execute("DELETE FROM calendars WHERE id = ?", (cid,))
        n_events += conn.execute("DELETE FROM events WHERE deleted = 1 AND deleted_at < ?", (cutoff,)).rowcount
    return n_events, len(old)


# --- membership -----------------------------------------------------------------


def members_of(conn: sqlite3.Connection, cal_id: str) -> list[int]:
    return [r[0] for r in conn.execute("SELECT user_id FROM cal_members WHERE calendar_id = ? ORDER BY user_id", (cal_id,))]


def member_row(conn: sqlite3.Connection, cal_id: str, user_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM cal_members WHERE calendar_id = ? AND user_id = ?", (cal_id, user_id)).fetchone()


def is_member(conn: sqlite3.Connection, cal_id: str, user_id: int) -> bool:
    return member_row(conn, cal_id, user_id) is not None


def add_member(conn: sqlite3.Connection, cal_id: str, user_id: int) -> bool:
    """Add a user and, like for lists, their owner, the owner's owner and so on. True when a row was added."""
    added = False
    uid: int | None = user_id
    seen: set[int] = set()
    while uid is not None and uid not in seen:
        seen.add(uid)
        added |= conn.execute("INSERT OR IGNORE INTO cal_members (calendar_id, user_id) VALUES (?,?)", (cal_id, uid)).rowcount > 0
        row = conn.execute("SELECT owner_id FROM users WHERE id = ?", (uid,)).fetchone()
        uid = row[0] if row else None
    return added


def owns_member_of(conn: sqlite3.Connection, cal_id: str, owner_id: int) -> bool:
    """True when some other member of the calendar has this user as owner."""
    return (
        conn.execute(
            """SELECT 1 FROM cal_members m JOIN users u ON u.id = m.user_id
               WHERE m.calendar_id = ? AND u.owner_id = ? AND u.id != ?""",
            (cal_id, owner_id, owner_id),
        ).fetchone()
        is not None
    )


def bump_calendar(conn: sqlite3.Connection, cal_id: str, events: bool = False) -> None:
    conn.execute("UPDATE calendars SET rev = ? WHERE id = ?", (db.bump_rev(conn), cal_id))
    if events:
        for (eid,) in conn.execute("SELECT id FROM events WHERE calendar_id = ?", (cal_id,)).fetchall():
            conn.execute("UPDATE events SET rev = ? WHERE id = ?", (db.bump_rev(conn), eid))


def soft_delete_calendar(conn: sqlite3.Connection, cal_id: str, ts: int, events: bool = True) -> None:
    conn.execute(
        "UPDATE calendars SET deleted = 1, deleted_at = ?, rev = ? WHERE id = ?", (ts, db.bump_rev(conn), cal_id)
    )
    if events:
        for (eid,) in conn.execute("SELECT id FROM events WHERE calendar_id = ? AND deleted = 0", (cal_id,)).fetchall():
            conn.execute(
                "UPDATE events SET deleted = 1, deleted_at = ?, rev = ? WHERE id = ?", (ts, db.bump_rev(conn), eid)
            )


# --- serialisation ----------------------------------------------------------------


def calendar_json(conn: sqlite3.Connection, row: sqlite3.Row, user_id: int) -> dict:
    m = member_row(conn, row["id"], user_id)
    create_in = None
    if row["source_id"] and row["owner"] == user_id:  # only the owner of the source sees the setting
        src = conn.execute("SELECT create_in FROM cal_sources WHERE id = ?", (row["source_id"],)).fetchone()
        create_in = src["create_in"] if src else None
    return {
        "id": row["id"],
        "name": row["name"],
        "color": row["color"],
        "kind": row["kind"],
        "source_id": row["source_id"],
        "writable": bool(row["writable"]),
        "owner": row["owner"],
        "members": members_of(conn, row["id"]),
        "deleted": bool(row["deleted"]),
        "deleted_at": row["deleted_at"],
        "rev": row["rev"],
        "hidden": bool(m["hidden"]) if m else False,
        "my_color": m["my_color"] if m else None,
        "muted": bool(m["muted"]) if m else False,
        "create_in": create_in,
    }


def event_json(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "calendar_id": row["calendar_id"],
        "title": row["title"],
        "all_day": bool(row["all_day"]),
        "start": row["dt_start"],
        "end": row["dt_end"],
        "tz": row["tz"],
        "location": row["location"],
        "notes": row["notes"],
        "url": row["url"],
        "meeting_url": row["meeting_url"],
        "attendees": json.loads(row["attendees"]) if row["attendees"] else None,
        "repeat": row["repeat"],
        "repeat_until": row["repeat_until"],
        "exdates": json.loads(row["exdates"]) if row["exdates"] else None,
        "series_id": row["series_id"],
        "occurrence_start": row["occurrence_start"],
        "reminder": row["reminder"],
        "reminder_via": row["reminder_via"],
        "created_by": row["created_by"],
        "sync_error": row["push_error"],
        "move_from": row["move_from"],
        "deleted": bool(row["deleted"]),
        "deleted_at": row["deleted_at"],
        "rev": row["rev"],
    }


# --- sources -----------------------------------------------------------------------


def source_json(row: sqlite3.Row) -> dict:
    """A source as the client sees it: never the credentials.

    `reconnect_to_edit`: a Google grant without a write scope; connecting again allows editing.
    """
    return {
        "id": row["id"],
        "kind": row["kind"],
        "label": row["label"],
        "status": row["status"],
        "error": row["error"],
        "last_sync": row["last_sync"],
        "create_in": row["create_in"],
        "calendars": json.loads(row["remote_cals"]),
        "reconnect_to_edit": row["kind"] == "google" and not google.can_write(json.loads(row["creds"])),
    }
