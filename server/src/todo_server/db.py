"""SQLite storage, auth helpers and record serialisation."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from . import live

# Accounts and sign-in.
ACCOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    pw_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS push_subs (
    endpoint TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS push_subs_user ON push_subs(user_id);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    rev INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta (id, rev) VALUES (1, 0);

-- A sign-in from the public listener waiting for an admin. id = sha256 of the secret the device polls with.
CREATE TABLE IF NOT EXISTS pending_devices (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device TEXT NOT NULL DEFAULT '',
    ip TEXT,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    decided_by INTEGER
);

CREATE TABLE IF NOT EXISTS lists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'tasks',
    position REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    rev INTEGER NOT NULL,
    field_ts TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS lists_rev ON lists(rev);

CREATE TABLE IF NOT EXISTS list_members (
    list_id TEXT NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (list_id, user_id)
);
CREATE INDEX IF NOT EXISTS members_user ON list_members(user_id);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    list_id TEXT NOT NULL REFERENCES lists(id),
    text TEXT NOT NULL,
    store TEXT,
    notes TEXT NOT NULL DEFAULT '',
    done INTEGER NOT NULL DEFAULT 0,
    done_at INTEGER,
    due TEXT,
    remind_at TEXT,
    repeat TEXT,
    reminded_at TEXT,
    position REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    rev INTEGER NOT NULL,
    field_ts TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS items_rev ON items(rev);
CREATE INDEX IF NOT EXISTS items_list ON items(list_id);

CREATE TABLE IF NOT EXISTS item_moves (
    item_id TEXT NOT NULL,
    from_list TEXT NOT NULL,
    rev INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS item_moves_rev ON item_moves(rev);

-- Personal Focus flag: one row per (user, item); active = 0 means "removed" and still syncs.
CREATE TABLE IF NOT EXISTS item_focus (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    ts INTEGER NOT NULL DEFAULT 0,
    rev INTEGER NOT NULL,
    PRIMARY KEY (user_id, item_id)
);
CREATE INDEX IF NOT EXISTS item_focus_user_rev ON item_focus(user_id, rev);
"""

# Sign-in attempts and public 404 counts (see signins.py).
SIGNIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS signin_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at INTEGER NOT NULL,
    route TEXT NOT NULL,
    username TEXT NOT NULL,
    ip TEXT,
    kind TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS signin_events_at ON signin_events(at);
CREATE TABLE IF NOT EXISTS signin_daily (
    day TEXT NOT NULL,
    route TEXT NOT NULL,
    kind TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, route, kind)
);
CREATE TABLE IF NOT EXISTS public_404_daily (
    day TEXT NOT NULL,
    path TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, path)
);
"""

# Columns added after the first release: (table, column, type).
MIGRATIONS = [
    ("items", "remind_at", "TEXT"),
    ("items", "repeat", "TEXT"),
    ("items", "reminded_at", "TEXT"),
    ("users", "is_admin", "INTEGER NOT NULL DEFAULT 0"),
    ("items", "tags", "TEXT"),
    ("items", "remind_email", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "email", "TEXT"),
    ("users", "owner_id", "INTEGER REFERENCES users(id)"),
    ("lists", "color", "INTEGER"),
    ("lists", "checklist", "INTEGER NOT NULL DEFAULT 0"),
    # Per-user view of a list: existing members keep every list pinned.
    ("list_members", "pinned", "INTEGER NOT NULL DEFAULT 1"),
    ("list_members", "pin_pos", "REAL"),
    ("list_members", "pin_ts", "TEXT NOT NULL DEFAULT '{}'"),
    ("tokens", "last_used_at", "INTEGER"),
    # The user's Inbox, so renaming it does not lose it. Backfilled once, from the old name rule.
    ("users", "inbox_id", "TEXT"),
    # When the record was deleted (ms), set from the write's ts. Backfilled once from field_ts.
    ("items", "deleted_at", "INTEGER"),
    ("lists", "deleted_at", "INTEGER"),
    # Token kind: 'user'. Old databases still hold kind 'agent' tokens (see todo-admin purge-chat); they never match.
    ("tokens", "kind", "TEXT NOT NULL DEFAULT 'user'"),
    # Which listener the token was issued on ('tailnet' or 'public') and the coarse IP of its last use.
    ("tokens", "route", "TEXT NOT NULL DEFAULT 'tailnet'"),
    ("tokens", "last_ip", "TEXT"),
    # Which app (todo, calendar) owns a push subscription; NULL = not yet known.
    ("push_subs", "app", "TEXT"),
    # The login token that created the subscription: when that token ends (logout, revoked device, idle expiry,
    # password reset), so does the subscription. NULL = made before this column existed.
    ("push_subs", "token_hash", "TEXT"),
    # Task state: 'normal', 'waiting' or 'later' (shared); who/what is awaited; follow-up or return date.
    ("items", "state", "TEXT NOT NULL DEFAULT 'normal'"),
    ("items", "waiting_for", "TEXT"),
    ("items", "state_date", "TEXT"),
    # Subtask: id of the parent item in the same list (one level only), NULL for a top-level task.
    ("items", "parent_id", "TEXT"),
    # Personal setting: most tasks in Focus at once (0 = no limit).
    ("users", "focus_limit", "INTEGER NOT NULL DEFAULT 5"),
    # When a Later task was last woken by its date (ms); NULL = never. Set by the server only.
    ("items", "woke_at", "INTEGER"),
    # Weekly review, per user. Day is 0 (Sunday) to 6 (Saturday), time is local "HH:MM" of the user's device.
    ("users", "review_enabled", "INTEGER NOT NULL DEFAULT 1"),
    ("users", "review_day", "INTEGER NOT NULL DEFAULT 5"),
    ("users", "review_time", "TEXT NOT NULL DEFAULT '14:00'"),
    ("users", "last_review_at", "INTEGER"),
    ("users", "review_snoozed_until", "INTEGER"),
    # Pending public sign-in: the match code shown on both screens, and the server's own reading of the User-Agent.
    ("pending_devices", "code", "TEXT"),
    ("pending_devices", "ua", "TEXT"),
    # GTD projects: kind 'task', 'project' or 'reference'; a project's short name, its goal, Any order (1) or
    # In order (0), and the area key (one of the user's `areas`, see areas_of). Old tasks with subtasks become projects once.
    ("items", "kind", "TEXT NOT NULL DEFAULT 'task'"),
    ("items", "name", "TEXT"),
    ("items", "goal", "TEXT"),
    ("items", "parallel", "INTEGER NOT NULL DEFAULT 0"),
    ("items", "area", "TEXT"),
    # The user's private "Tasks" list (created on first use, see ensure_tasks_list), and when the
    # one-time lists wizard was finished or dismissed (ms; NULL = not yet), so it shows once across devices.
    ("users", "tasks_id", "TEXT"),
    ("users", "lists_wizard_at", "INTEGER"),
    # GTD areas, per user: JSON [{"key", "name"}, ...]; NULL = the defaults (Work, Personal) until first edited.
    ("users", "areas", "TEXT"),
    # Optional screens, per user: Focus and Today. NULL = never set = off (pure GTD).
    ("users", "focus_on", "INTEGER"),
    ("users", "today_on", "INTEGER"),
    # Style: "gtd" (everything) or "simple" (lists and tasks only). NULL = never set = gtd.
    ("users", "style", "TEXT"),
    # GTD contexts (places), per user: JSON [{"key", "name"}, ...]; NULL = none (the feature is invisible until set).
    # An item has at most one context key; a step has its own (it does not follow its project).
    ("users", "contexts", "TEXT"),
    ("items", "context", "TEXT"),
    # A suggestion for Clarify on an inbox item (JSON object, see sync.clean_suggestion); NULL = none.
    # Set only through PUT /api/items/{id}/suggestion; cleared when the item leaves the Inbox.
    ("items", "suggestion", "TEXT"),
]

# Deleted records older than this are removed for good (ms).
TRASH_MS = 180 * 24 * 3600 * 1000

# A token's last_used_at and last_ip are rewritten at most this often (ms).
LAST_USED_THROTTLE_MS = 60 * 1000

# A public token unused for this long stops working (ms).
PUBLIC_TOKEN_IDLE_MS = 90 * 24 * 3600 * 1000

# A sign-in waiting for approval expires after this long (ms).
PENDING_MS = 15 * 60 * 1000

def default_store_set() -> list[str]:
    """Stores offered to a user who has not set their own: TODO_DEFAULT_STORES (comma separated), else none."""
    return [s.strip() for s in os.environ.get("TODO_DEFAULT_STORES", "").split(",") if s.strip()]

DEFAULT_AREAS = [{"key": "work", "name": "Work"}, {"key": "personal", "name": "Personal"}]
MAX_AREAS, MAX_AREA_NAME = 20, 40


def areas_of(row: sqlite3.Row | None) -> list[dict]:
    """A user's GTD areas: the stored list, or the defaults while the user has not edited them."""
    raw = row["areas"] if row is not None and "areas" in row.keys() else None
    if raw:
        try:
            got = json.loads(raw)
            if isinstance(got, list):
                return got
        except ValueError:
            pass
    return [dict(a) for a in DEFAULT_AREAS]


def contexts_of(row: sqlite3.Row | None) -> list[dict]:
    """A user's contexts (places): the stored list, or none."""
    raw = row["contexts"] if row is not None and "contexts" in row.keys() else None
    if raw:
        try:
            got = json.loads(raw)
            if isinstance(got, list):
                return got
        except ValueError:
            pass
    return []


def clean_contexts(contexts: list) -> list[dict]:
    """Checked contexts for storage, or ValueError; same rules as the areas."""
    return clean_areas(contexts, "context")


def clean_areas(areas: list, noun: str = "area") -> list[dict]:
    """Checked areas for storage, or ValueError. Keys are unique (case-insensitive) and at most 40
    characters (the item field `area`); names are 1 to 40 characters."""
    areas_ = noun  # the word used in the messages
    if len(areas) > MAX_AREAS:
        raise ValueError(f"at most {MAX_AREAS} {areas_}s")
    out, seen = [], set()
    for a in areas:
        key = a.key.strip() if isinstance(a.key, str) else ""
        name = " ".join(a.name.split()) if isinstance(a.name, str) else ""
        if not key or len(key) > 40:
            raise ValueError(f"a {areas_} key must be 1 to 40 characters")
        if not name or len(name) > MAX_AREA_NAME:
            raise ValueError(f"a {areas_} name must be 1 to {MAX_AREA_NAME} characters")
        if key.casefold() in seen:
            raise ValueError(f"duplicate {areas_} key: {key}")
        seen.add(key.casefold())
        out.append({"key": key, "name": name})
    return out


def get_store_set(conn: sqlite3.Connection, uid: int | None = None) -> list[str]:
    """A user's store list. Until the user edits it: the older shared list if there is one, else the defaults."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"store_set:{uid}",)).fetchone() if uid else None
    row = row or conn.execute("SELECT value FROM settings WHERE key = 'store_set'").fetchone()
    return json.loads(row[0]) if row else default_store_set()


def set_store_set(conn: sqlite3.Connection, stores: list[str], commit: bool = True, uid: int | None = None) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (f"store_set:{uid}" if uid else "store_set", json.dumps(stores)),
    )
    if commit:
        conn.commit()


_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("dummy-password-for-timing")


def default_db_path() -> Path:
    return Path(os.environ.get("TODO_DB") or "~/.local/share/todo/todo.db").expanduser()


def now_ms() -> int:
    return int(time.time() * 1000)


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def end_logins(conn: sqlite3.Connection, user_id: int, keep_token_hash: str | None = None) -> int:
    """End the login tokens of a user (all, or all but one device). The push subscriptions of ended tokens go with
    them (trigger), and with no device kept also the older ones that belong to no token. Bridge keys are not touched.
    Call inside a transaction. Returns the number of tokens ended."""
    n = conn.execute(
        "DELETE FROM tokens WHERE user_id = ? AND token_hash IS NOT ?", (user_id, keep_token_hash)
    ).rowcount
    if keep_token_hash is None:
        conn.execute("DELETE FROM push_subs WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM pending_devices WHERE user_id = ? AND status = 'pending'", (user_id,))
    return n


def secure_db_files(path: str | Path) -> None:
    """The database and its -wal/-shm files are for the owner only (mode 600), whatever they were made with."""
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(str(path) + suffix, 0o600)
        except FileNotFoundError:
            pass


def init_db(path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript(ACCOUNT_SCHEMA + SCHEMA)
        added = set()
        for table, col, typ in MIGRATIONS:
            if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                added.add((table, col))
                if (table, col) == ("users", "is_admin"):
                    # Existing installs: the first user becomes the admin.
                    conn.execute(
                        "UPDATE users SET is_admin = 1 WHERE id = (SELECT MIN(id) FROM users)"
                    )
                if (table, col) == ("users", "inbox_id"):
                    _backfill_inbox_ids(conn)
                if col == "deleted_at":
                    _backfill_deleted_at(conn, table)
        conn.execute("CREATE INDEX IF NOT EXISTS items_parent ON items(parent_id)")
        if ("items", "kind") in added:
            migrate_projects(conn)
        conn.execute(
            """CREATE TRIGGER IF NOT EXISTS tokens_end_push AFTER DELETE ON tokens
               BEGIN DELETE FROM push_subs WHERE token_hash = OLD.token_hash; END"""
        )
        _clean_numbers(conn)
        conn.executescript(SIGNIN_SCHEMA)
        from . import bridge  # late import: bridge uses this module

        bridge.create_tables(conn)
        secure_db_files(path)  # while open, so the -wal and -shm files are there too
    finally:
        conn.close()


def _clean_numbers(conn: sqlite3.Connection) -> None:
    """Old rows with an infinite or absurd position (once accepted from a client) made every sync of the
    list fail. Put such rows at the end of their list and bump their rev so clients fetch them."""
    ok = "position BETWEEN -1e15 AND 1e15"
    for table in ("items", "lists"):
        if conn.execute(f"SELECT 1 FROM {table} WHERE NOT ({ok}) LIMIT 1").fetchone():
            conn.execute(
                f"UPDATE {table} SET position = ?, rev = ? WHERE NOT ({ok})", (float(now_ms()), bump_rev(conn))
            )
    conn.execute("UPDATE list_members SET pin_pos = NULL WHERE NOT (pin_pos BETWEEN -1e15 AND 1e15)")


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def migrate_projects(conn: sqlite3.Connection, now: int | None = None) -> int:
    """Top-level tasks with live subtasks become projects named after their text. Idempotent.

    An ordinary write (new rev, field timestamps for kind and name), so every client pulls the change.
    Returns the number of items changed.
    """
    ts = now or now_ms()
    rows = conn.execute(
        """SELECT * FROM items p WHERE p.kind = 'task' AND p.parent_id IS NULL AND p.deleted = 0
             AND EXISTS (SELECT 1 FROM items k WHERE k.parent_id = p.id AND k.deleted = 0 AND k.list_id = p.list_id)"""
    ).fetchall()
    for r in rows:
        fts = field_ts_of(r)
        fts["kind"] = max(ts, fts.get("kind", 0))
        name = r["name"]
        if not name:
            name = r["text"][:200]
            fts["name"] = max(ts, fts.get("name", 0))
        conn.execute(
            "UPDATE items SET kind = 'project', name = ?, field_ts = ?, rev = ? WHERE id = ?",
            (name, json.dumps(fts), bump_rev(conn), r["id"]),
        )
    return len(rows)


def _backfill_deleted_at(conn: sqlite3.Connection, table: str) -> None:
    """Fill deleted_at of rows deleted before the column existed, and give them a new rev so clients re-pull."""
    fallback = "created_at" if table == "items" else str(now_ms())
    rows = conn.execute(
        f"SELECT id, COALESCE(json_extract(field_ts, '$.deleted'), {fallback}) AS t FROM {table} WHERE deleted = 1"
    ).fetchall()
    for r in rows:
        conn.execute(f"UPDATE {table} SET deleted_at = ?, rev = ? WHERE id = ?", (r["t"], bump_rev(conn), r["id"]))


def purge_deleted(conn: sqlite3.Connection, now: int | None = None) -> tuple[int, int]:
    """Remove items and lists deleted more than TRASH_MS ago. Returns (items, lists) removed.

    Items of a purged list go with it. Memberships go by ON DELETE CASCADE.
    """
    cutoff = (now_ms() if now is None else now) - TRASH_MS
    with tx(conn):
        old_lists = [r[0] for r in conn.execute("SELECT id FROM lists WHERE deleted = 1 AND deleted_at < ?", (cutoff,))]
        n_items = 0
        for lid in old_lists:
            n_items += conn.execute("DELETE FROM items WHERE list_id = ?", (lid,)).rowcount
        n_items += conn.execute("DELETE FROM items WHERE deleted = 1 AND deleted_at < ?", (cutoff,)).rowcount
        conn.execute("DELETE FROM item_moves WHERE item_id NOT IN (SELECT id FROM items)")
        conn.execute("DELETE FROM item_focus WHERE item_id NOT IN (SELECT id FROM items)")
        for lid in old_lists:
            conn.execute("UPDATE users SET inbox_id = NULL WHERE inbox_id = ?", (lid,))
            conn.execute("UPDATE users SET tasks_id = NULL WHERE tasks_id = ?", (lid,))
            conn.execute("DELETE FROM lists WHERE id = ?", (lid,))
    return n_items, len(old_lists)


def _backfill_inbox_ids(conn: sqlite3.Connection) -> None:
    """Point each user at their oldest task list named "Inbox" or "<display name> inbox"."""
    for u in conn.execute("SELECT id, display_name FROM users").fetchall():
        row = conn.execute(
            """SELECT l.id FROM lists l JOIN list_members m ON m.list_id = l.id
               WHERE m.user_id = ? AND l.kind = 'tasks' AND l.deleted = 0
                 AND (l.name = 'Inbox' OR l.name = ?)
               ORDER BY l.position, l.rowid LIMIT 1""",
            (u["id"], inbox_name(u["display_name"])),
        ).fetchone()
        if row:
            conn.execute("UPDATE users SET inbox_id = ? WHERE id = ?", (row["id"], u["id"]))


@contextlib.contextmanager
def tx(conn: sqlite3.Connection):
    """One write transaction; commits on success, rolls back on error.

    After a commit that bumped the revision, every member of a changed list or
    item's list (also its previous list) gets a live-update signal. A database without a revision
    table gets only the transaction.
    """
    conn.execute("BEGIN IMMEDIATE")
    start = current_rev(conn) if _has_table(conn, "meta") else None
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        uids = _changed_users(conn, start) if start is not None and current_rev(conn) != start else ()
        conn.execute("COMMIT")
        if uids:
            live.notify(uids)


def _changed_users(conn: sqlite3.Connection, start: int) -> list[int]:
    """Members of every list whose list, items or item moves changed after rev start."""
    rows = conn.execute(
        """SELECT DISTINCT user_id FROM list_members WHERE list_id IN (
               SELECT id FROM lists WHERE rev > ?
               UNION SELECT list_id FROM items WHERE rev > ?
               UNION SELECT from_list FROM item_moves WHERE rev > ?)""",
        (start, start, start),
    ).fetchall()
    uids = {r[0] for r in rows}
    # Focus is personal: only its owner is told.
    uids.update(r[0] for r in conn.execute("SELECT DISTINCT user_id FROM item_focus WHERE rev > ?", (start,)))
    return sorted(uids)


def bump_rev(conn: sqlite3.Connection) -> int:
    conn.execute("UPDATE meta SET rev = rev + 1 WHERE id = 1")
    return conn.execute("SELECT rev FROM meta WHERE id = 1").fetchone()[0]


def current_rev(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT rev FROM meta WHERE id = 1").fetchone()[0]


# --- auth -------------------------------------------------------------------


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(pw_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(pw_hash or _DUMMY_HASH, password) and pw_hash is not None
    except (VerificationError, InvalidHashError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_token(
    conn: sqlite3.Connection, user_id: int, device: str, route: str = "tailnet", ip: str | None = None
) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO tokens (token_hash, user_id, device, created_at, route, last_ip) VALUES (?,?,?,?,?,?)",
        (token_hash(token), user_id, device, now_ms(), route, ip),
    )
    return token


def user_for_token(
    conn: sqlite3.Connection, token: str, public: bool = False, ip: str | None = None
) -> sqlite3.Row | None:
    """The user of a *user* token. Agent tokens never match, so every endpoint
    that authenticates through this function answers 401 to them.

    On the public listener (`public=True`) only tokens issued there match, and
    one unused for PUBLIC_TOKEN_IDLE_MS is deleted. `ip` is the coarse client address."""
    th = token_hash(token)
    row = conn.execute(
        "SELECT u.*, t.route AS t_route, t.created_at AS t_created, t.last_used_at AS t_used "
        "FROM tokens t JOIN users u ON u.id = t.user_id "
        "WHERE t.token_hash = ? AND t.kind = 'user'",
        (th,),
    ).fetchone()
    if row is None:
        return None
    now = now_ms()
    if public and row["t_route"] != "public":
        return None
    if row["t_route"] == "public" and now - (row["t_used"] or row["t_created"]) > PUBLIC_TOKEN_IDLE_MS:
        conn.execute("DELETE FROM tokens WHERE token_hash = ?", (th,))
        return None
    # Throttled: one write per token per LAST_USED_THROTTLE_MS, not per request.
    conn.execute(
        "UPDATE tokens SET last_used_at = ?, last_ip = COALESCE(?, last_ip) WHERE token_hash = ? "
        "AND (last_used_at IS NULL OR last_used_at < ?)",
        (now, ip, th, now - LAST_USED_THROTTLE_MS),
    )
    return row


def token_public_id(th: str) -> str:
    return th[:12]


def get_user_by_name(conn: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


# --- admin operations ---------------------------------------------------------


def create_list(
    conn: sqlite3.Connection,
    name: str,
    kind: str,
    member_ids: list[int],
    list_id: str | None = None,
    pinned_ids: tuple[int, ...] = (),
) -> str:
    """Create a list. Members are unpinned unless listed in pinned_ids."""
    list_id = list_id or str(uuid.uuid4())
    rev = bump_rev(conn)
    conn.execute(
        "INSERT INTO lists (id, name, kind, position, deleted, rev, field_ts) VALUES (?,?,?,?,0,?,'{}')",
        (list_id, name, kind, float(now_ms()), rev),
    )
    for uid in member_ids:
        add_list_member(conn, list_id, uid, pinned=uid in pinned_ids)
    return list_id


def add_list_member(
    conn: sqlite3.Connection, list_id: str, user_id: int, pinned: bool = False
) -> bool:
    """Add a user to a list, and with them their owner, their owner's owner, and so on.

    Only user_id itself can be pinned (the creator); owners added with them are unpinned.

    The single place where list membership is created. Returns True when at least
    one row was added. Callers that add to an existing list must then call
    bump_list_and_items so the change reaches sync.
    """
    added = False
    uid: int | None = user_id
    seen: set[int] = set()
    while uid is not None and uid not in seen:
        seen.add(uid)
        added |= (
            conn.execute(
                "INSERT OR IGNORE INTO list_members (list_id, user_id, pinned) VALUES (?,?,?)",
                (list_id, uid, int(pinned and uid == user_id)),
            ).rowcount
            > 0
        )
        row = conn.execute("SELECT owner_id FROM users WHERE id = ?", (uid,)).fetchone()
        uid = row[0] if row else None
    return added


def owns_member_of(conn: sqlite3.Connection, list_id: str, owner_id: int) -> bool:
    """True when some member of the list (other than the owner) has this user as owner."""
    return (
        conn.execute(
            """SELECT 1 FROM list_members m JOIN users u ON u.id = m.user_id
               WHERE m.list_id = ? AND u.owner_id = ? AND u.id != ?""",
            (list_id, owner_id, owner_id),
        ).fetchone()
        is not None
    )


def inbox_name(display_name: str) -> str:
    return f"{display_name} inbox"


def add_user(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    display_name: str | None = None,
    owner_id: int | None = None,
) -> int:
    """Create a user and their personal "Inbox" list. Raises sqlite3.IntegrityError if taken.

    With an owner, the owner joins the Inbox and it is named "<display name> inbox"
    so the owner does not see two lists called "Inbox".
    """
    display_name = display_name or username
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO users (username, display_name, pw_hash, owner_id) VALUES (?,?,?,?)",
            (username, display_name, hash_password(password), owner_id),
        )
        uid = cur.lastrowid
        inbox = create_list(
            conn, inbox_name(display_name) if owner_id else "Inbox", "tasks", [uid], pinned_ids=(uid,)
        )
        conn.execute("UPDATE users SET inbox_id = ? WHERE id = ?", (inbox, uid))
    return uid


def is_inbox(conn: sqlite3.Connection, list_id: str) -> bool:
    """True when the list is some user's Inbox (such a list cannot be deleted)."""
    return conn.execute("SELECT 1 FROM users WHERE inbox_id = ?", (list_id,)).fetchone() is not None


def inbox_of(conn: sqlite3.Connection, user_id: int) -> str | None:
    row = conn.execute("SELECT inbox_id FROM users WHERE id = ?", (user_id,)).fetchone()
    return row[0] if row else None


def tasks_name(display_name: str) -> str:
    return f"{display_name} tasks"


def is_tasks_list(conn: sqlite3.Connection, list_id: str) -> bool:
    """True when the list is some user's private Tasks list (it cannot be deleted or shared)."""
    return conn.execute("SELECT 1 FROM users WHERE tasks_id = ?", (list_id,)).fetchone() is not None


def tasks_of(conn: sqlite3.Connection, user_id: int) -> str | None:
    """The user's Tasks list id, or None while it was never needed."""
    row = conn.execute("SELECT tasks_id FROM users WHERE id = ?", (user_id,)).fetchone()
    return row[0] if row else None


def ensure_tasks_list(conn: sqlite3.Connection, user_id: int) -> str:
    """The user's private "Tasks" list, created on first use. Idempotent; call inside tx().

    A list the user is no longer a member of, or one that is deleted, is replaced by a new one. With an
    owner the list is named "<display name> tasks", like the Inbox, so the owner does not see two "Tasks".
    """
    lid = tasks_of(conn, user_id)
    if lid:
        ok = conn.execute(
            """SELECT 1 FROM lists l JOIN list_members m ON m.list_id = l.id
               WHERE l.id = ? AND m.user_id = ? AND l.deleted = 0""",
            (lid, user_id),
        ).fetchone()
        if ok:
            return lid
    u = conn.execute("SELECT display_name, owner_id FROM users WHERE id = ?", (user_id,)).fetchone()
    name = tasks_name(u["display_name"]) if u["owner_id"] else "Tasks"
    lid = create_list(conn, name, "tasks", [user_id], pinned_ids=(user_id,))
    conn.execute("UPDATE users SET tasks_id = ? WHERE id = ?", (lid, user_id))
    return lid


def set_owner(conn: sqlite3.Connection, user_id: int, owner_id: int | None) -> None:
    """Set or clear a user's owner and make the owner a member of all the user's lists.

    The user's default Inbox, if still named "Inbox", is renamed "<display name> inbox"
    through the normal synced write. Raises ValueError for self-ownership, cycles
    and unknown owners.
    """
    from . import sync  # sync imports db; import here to avoid a cycle

    with tx(conn):
        if owner_id is not None:
            if owner_id == user_id:
                raise ValueError("a user cannot own themselves")
            if conn.execute("SELECT 1 FROM users WHERE id = ?", (owner_id,)).fetchone() is None:
                raise ValueError("no such owner")
            up: int | None = owner_id
            while up is not None:  # the chain is acyclic, so this ends
                if up == user_id:
                    raise ValueError("ownership cycle")
                row = conn.execute("SELECT owner_id FROM users WHERE id = ?", (up,)).fetchone()
                up = row[0] if row else None
        conn.execute("UPDATE users SET owner_id = ? WHERE id = ?", (owner_id, user_id))
        if owner_id is None:
            return
        lists = conn.execute(
            """SELECT l.id, l.name FROM lists l JOIN list_members m ON m.list_id = l.id
               WHERE m.user_id = ? AND l.deleted = 0 ORDER BY l.position, l.rowid""",
            (user_id,),
        ).fetchall()
        # The default Inbox is the list users.inbox_id points at, if still named "Inbox".
        inbox_id = inbox_of(conn, user_id)
        inbox = next((r["id"] for r in lists if r["id"] == inbox_id and r["name"] == "Inbox"), None)
        if inbox is not None:
            name = conn.execute("SELECT display_name FROM users WHERE id = ?", (user_id,)).fetchone()[0]
            sync.apply_change(
                conn,
                user_id,
                {"entity": "list", "id": inbox, "ts": now_ms(), "fields": {"name": inbox_name(name)}},
            )
        # The same for the Tasks list, if the user has one and it is still named "Tasks".
        tasks_id = tasks_of(conn, user_id)
        if any(r["id"] == tasks_id and r["name"] == "Tasks" for r in lists):
            name = conn.execute("SELECT display_name FROM users WHERE id = ?", (user_id,)).fetchone()[0]
            sync.apply_change(
                conn,
                user_id,
                {"entity": "list", "id": tasks_id, "ts": now_ms(), "fields": {"name": tasks_name(name)}},
            )
        for r in lists:
            if add_list_member(conn, r["id"], user_id):
                bump_list_and_items(conn, r["id"])


# --- serialisation ------------------------------------------------------------


def visible_users(conn: sqlite3.Connection, me: int, public: bool) -> list[dict]:
    """The users a client may list. On the tailnet everyone; from the internet only the caller and the people
    they already share a list or calendar with (anyone else is invited by typing the username)."""
    if not public:
        return [user_json(r) for r in conn.execute("SELECT * FROM users ORDER BY id")]
    rows = conn.execute(
        """SELECT * FROM users u WHERE u.id = :me
           OR EXISTS (SELECT 1 FROM list_members a JOIN list_members b ON a.list_id = b.list_id
                      WHERE a.user_id = :me AND b.user_id = u.id)
           OR EXISTS (SELECT 1 FROM cal_members a JOIN cal_members b ON a.calendar_id = b.calendar_id
                      WHERE a.user_id = :me AND b.user_id = u.id)
           ORDER BY u.id""",
        {"me": me},
    )
    return [user_json(r) for r in rows]


def user_json(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "username": row["username"], "display_name": row["display_name"]}


def self_json(row: sqlite3.Row) -> dict:
    """The user as they see themselves: includes is_admin and inbox_id."""
    return {
        **user_json(row),
        "is_admin": bool(row["is_admin"]),
        "email": row["email"] if "email" in row.keys() else None,
        "inbox_id": row["inbox_id"] if "inbox_id" in row.keys() else None,
        "tasks_id": row["tasks_id"] if "tasks_id" in row.keys() else None,
        "lists_wizard_at": row["lists_wizard_at"] if "lists_wizard_at" in row.keys() else None,
        "focus_limit": row["focus_limit"] if "focus_limit" in row.keys() else 5,
        "areas": areas_of(row),
        "contexts": contexts_of(row),
        **screens_json(row),
        **review_json(row),
    }


def screens_json(row: sqlite3.Row | None) -> dict:
    """The user's screen settings: whether Focus and Today are on (both off until set) and the style, gtd or simple."""
    keys = row.keys() if row is not None else ()
    return {
        "focus_on": bool(row["focus_on"]) if "focus_on" in keys else False,
        "today_on": bool(row["today_on"]) if "today_on" in keys else False,
        "style": "simple" if "style" in keys and row["style"] == "simple" else "gtd",
    }


def review_json(row: sqlite3.Row) -> dict:
    """The user's weekly-review settings (flat keys, as /api/me and PATCH /api/me use them)."""
    keys = row.keys()
    return {
        "review_enabled": bool(row["review_enabled"]) if "review_enabled" in keys else True,
        "review_day": row["review_day"] if "review_day" in keys else 5,
        "review_time": row["review_time"] if "review_time" in keys else "14:00",
        "last_review_at": row["last_review_at"] if "last_review_at" in keys else None,
        "review_snoozed_until": row["review_snoozed_until"] if "review_snoozed_until" in keys else None,
    }


def touched_at(row: sqlite3.Row) -> int:
    """When the item last changed in a way the user would notice (ms): the newest field stamp
    other than `position` (reordering is not a touch) and `suggestion` (not the user's own), or the creation time."""
    try:
        stamps = [v for k, v in json.loads(row["field_ts"]).items() if k not in ("position", "suggestion") and isinstance(v, int)]
    except (ValueError, AttributeError):
        stamps = []
    return max([row["created_at"] or 0, *stamps])


def set_admin(conn: sqlite3.Connection, user_id: int, on: bool) -> None:
    """Set or clear the admin flag. Raises ValueError when removing the last admin."""
    with tx(conn):
        if not on:
            others = conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_admin = 1 AND id != ?", (user_id,)
            ).fetchone()[0]
            cur = conn.execute("SELECT is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
            if cur and cur[0] and others == 0:
                raise ValueError("cannot remove the last admin")
        conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (int(on), user_id))


def members_of(conn: sqlite3.Connection, list_id: str) -> list[int]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT user_id FROM list_members WHERE list_id = ? ORDER BY user_id", (list_id,)
        )
    ]


def member_row(conn: sqlite3.Connection, list_id: str, user_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, user_id)
    ).fetchone()


def list_json_for(conn: sqlite3.Connection, row: sqlite3.Row, user_id: int) -> dict:
    """A list as one user sees it, with their own pinned and pin_pos."""
    return list_json(row, members_of(conn, row["id"]), member_row(conn, row["id"], user_id))


def list_json(row: sqlite3.Row, members: list[int], member: sqlite3.Row | None = None) -> dict:
    """List record; with the caller's list_members row it carries their pinned and pin_pos."""
    out = _list_json(row, members)
    if member is not None:
        out["pinned"] = bool(member["pinned"])
        out["pin_pos"] = member["pin_pos"]
    return out


def _list_json(row: sqlite3.Row, members: list[int]) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "color": row["color"],
        "checklist": bool(row["checklist"]),
        "position": row["position"],
        "deleted": bool(row["deleted"]),
        "deleted_at": row["deleted_at"],
        "members": members,
        "rev": row["rev"],
    }


def item_json(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "list_id": row["list_id"],
        "text": row["text"],
        "store": row["store"],
        "tags": json.loads(row["tags"]) if row["tags"] else None,
        "notes": row["notes"],
        "done": bool(row["done"]),
        "done_at": row["done_at"],
        "due": row["due"],
        "remind_at": row["remind_at"],
        "remind_email": bool(row["remind_email"]),
        "repeat": row["repeat"],
        "state": row["state"],
        "waiting_for": row["waiting_for"],
        "state_date": row["state_date"],
        "parent_id": row["parent_id"],
        "kind": row["kind"],
        "name": row["name"],
        "goal": row["goal"],
        "parallel": bool(row["parallel"]),
        "area": row["area"],
        "context": row["context"] if "context" in row.keys() else None,
        "suggestion": json.loads(row["suggestion"]) if "suggestion" in row.keys() and row["suggestion"] else None,
        "position": row["position"],
        "deleted": bool(row["deleted"]),
        "deleted_at": row["deleted_at"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "touched_at": touched_at(row),
        "woke_at": row["woke_at"],
        "rev": row["rev"],
    }


def is_member(conn: sqlite3.Connection, list_id: str, user_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM list_members WHERE list_id = ? AND user_id = ?", (list_id, user_id)
        ).fetchone()
        is not None
    )


def bump_list_and_items(conn: sqlite3.Connection, list_id: str) -> None:
    """Membership changed: give the list and all its items fresh revs."""
    conn.execute("UPDATE lists SET rev = ? WHERE id = ?", (bump_rev(conn), list_id))
    for (item_id,) in conn.execute("SELECT id FROM items WHERE list_id = ?", (list_id,)).fetchall():
        conn.execute("UPDATE items SET rev = ? WHERE id = ?", (bump_rev(conn), item_id))


def field_ts_of(row: sqlite3.Row) -> dict:
    return json.loads(row["field_ts"])


def clean_email(v) -> str | None:
    """Return a stripped email address, or None for empty. ValueError if it does not look like one."""
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("email must be a string")
    v = v.strip()
    if not v:
        return None
    if len(v) > 254 or not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", v):
        raise ValueError("invalid email address")
    return v
