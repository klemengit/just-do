"""The link from the chat service to todo: /api/bridge/* (docs/API.md "Bridge").

The chat service signs in with a bridge key: a random token of one user that works here and nowhere else. It reads
what the assistant may read, and carries out changes the user approved in the chat. A change is planned by
`plan_change`, which also writes the sentence the user says Yes to; the same plan is made again before it is carried
out, and any difference is a 409. Everything is written through `sync.apply_change` and `cal.sync.apply_change`,
like a change made in the apps.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from . import db, gate, live, repeat, sync
from .cal import db as cdb, reminders as cal_reminders, sync as cal_sync
from .cal.providers import WRITE_KINDS

log = logging.getLogger("todo.bridge")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bridge_keys (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    key_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER
);
CREATE TABLE IF NOT EXISTS bridge_changes (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    id TEXT NOT NULL,
    request TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, id)
);
"""

MAX_BODY = 512 * 1024  # bytes; notes may have 50 000 characters
CALLS_PER_MIN, WRITES_PER_MIN = 240, 60
KEEP_RESULTS_MS = 90 * 24 * 3600 * 1000
MAX_TASKS, MAX_EVENTS, MAX_PROJECTS, MAX_STEPS, MAX_NEXT, MAX_GROUP = 100, 500, 100, 50, 20, 50
MAX_EVENT_DAYS = 60
MAX_GUESTS = 20
READ_NOTES = 2000  # characters of notes in an answer; `notes_cut` tells when there is more
QUOTE = 500  # characters of one value shown in a summary
MAX_TITLE, MAX_LOCATION = 1000, 1000
MAX_SPAN_DAYS = 366  # longest event
SUGGEST_MAX_ITEMS = 50
SUGGEST_WAIT_MAX = 55
SUGGEST_KEEP_MS = 5 * 60 * 1000  # a request nobody fetched in this time is forgotten
SUGGEST_ONLINE_MS = 30 * 1000  # the chat service polled this recently: it is there


def create_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


# --- keys ---------------------------------------------------------------------


def set_key(conn: sqlite3.Connection, user_id: int) -> str:
    """New bridge key of a user; the old one stops working. Only its hash is stored. Call inside a transaction."""
    key = "bridge_" + secrets.token_urlsafe(32)
    conn.execute(
        "INSERT OR REPLACE INTO bridge_keys (user_id, key_hash, created_at) VALUES (?,?,?)",
        (user_id, db.token_hash(key), db.now_ms()),
    )
    return key


def revoke_key(conn: sqlite3.Connection, user_id: int) -> bool:
    return conn.execute("DELETE FROM bridge_keys WHERE user_id = ?", (user_id,)).rowcount > 0


def user_for_key(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT u.*, k.last_used_at AS k_used FROM bridge_keys k JOIN users u ON u.id = k.user_id WHERE k.key_hash = ?",
        (db.token_hash(key),),
    ).fetchone()
    now = db.now_ms()
    if row is not None and (row["k_used"] or 0) < now - 60_000:
        conn.execute("UPDATE bridge_keys SET last_used_at = ? WHERE user_id = ?", (now, row["id"]))
    return row


# --- suggestions asked by Clarify ------------------------------------------------

_suggest_lock = threading.Lock()
_suggest_asked: dict[int, int] = {}  # user id -> when Clarify asked (ms), until the chat service fetches it
_suggest_polled: dict[int, int] = {}  # user id -> when the chat service last waited here (ms)


def request_suggestions(user_id: int) -> dict:
    """Clarify opened: pass the request to the chat service, which waits in GET /api/bridge/suggest/wait.

    Never an error: `{queued: true}`, or `{queued: false, reason}` with `offline` (no chat service is waiting) or
    `running` (an earlier request was not fetched yet). Safe from any thread.
    """
    now = db.now_ms()
    with _suggest_lock:
        if now - _suggest_polled.get(user_id, 0) > SUGGEST_ONLINE_MS:
            return {"queued": False, "reason": "offline"}
        if now - _suggest_asked.get(user_id, 0) < SUGGEST_KEEP_MS:
            return {"queued": False, "reason": "running"}
        _suggest_asked[user_id] = now
    return {"queued": True}


def _take_suggest(user_id: int) -> bool:
    now = db.now_ms()
    with _suggest_lock:
        _suggest_polled[user_id] = now
        return now - _suggest_asked.pop(user_id, 0) < SUGGEST_KEEP_MS


_OPEN_INBOX = "FROM items WHERE list_id = ? AND deleted = 0 AND done = 0 AND parent_id IS NULL"


def suggest_input(conn: sqlite3.Connection, user: sqlite3.Row, suggested: bool = False) -> dict:
    """What a suggest run works from. `suggested`: also the items
    that have a suggestion."""
    uid = user["id"]
    inbox, tasks = db.inbox_of(conn, uid), db.tasks_of(conn, uid)
    items = [{"id": r["id"], "text": r["text"][:2000], "notes": (r["notes"] or "")[:1000], "due": r["due"],
              **({"suggestion": json.loads(r["suggestion"]) if r["suggestion"] else None,
                  "created_at": datetime.fromtimestamp(r["created_at"] / 1000, repeat.tz()).isoformat(timespec="seconds")}
                 if suggested else {})}
             for r in conn.execute(f"SELECT * {_OPEN_INBOX} {'' if suggested else 'AND suggestion IS NULL'} "
                                   "ORDER BY position, created_at LIMIT ?", (inbox, SUGGEST_MAX_ITEMS))]
    projects = []
    for p in conn.execute(
        "SELECT p.* FROM items p JOIN list_members m ON m.list_id = p.list_id AND m.user_id = ? "
        "WHERE p.kind = 'project' AND p.deleted = 0 AND p.done = 0 AND p.parent_id IS NULL AND p.list_id != ? "
        "ORDER BY p.position LIMIT 100", (uid, inbox or "")):
        steps = [r["text"][:200] for r in conn.execute(
            "SELECT text FROM items WHERE parent_id = ? AND deleted = 0 AND done = 0 ORDER BY position LIMIT 10", (p["id"],))]
        projects.append({"id": p["id"], "name": p["name"] or p["text"][:200], "goal": p["goal"], "area": p["area"],
                         "someday": p["state"] == "later", "steps": steps})
    lists = [{"id": r["id"], "name": r["name"], "kind": r["kind"]} for r in conn.execute(
        "SELECT l.* FROM lists l JOIN list_members m ON m.list_id = l.id AND m.user_id = ? "
        "WHERE l.deleted = 0 AND l.id != ? AND l.id != ? ORDER BY l.position", (uid, inbox or "", tasks or ""))]
    return {"items": items, "projects": projects, "areas": db.areas_of(user), "lists": lists}


def inbox_input(conn: sqlite3.Connection, user: sqlite3.Row) -> dict:
    """What the assistant clarifies the Inbox from."""
    uid = user["id"]
    total = conn.execute(f"SELECT COUNT(*) {_OPEN_INBOX}", (db.inbox_of(conn, uid),)).fetchone()[0]
    tasks = conn.execute("SELECT 1 FROM lists l JOIN list_members m ON m.list_id = l.id WHERE l.id = ? AND m.user_id = ? "
                         "AND l.deleted = 0", (db.tasks_of(conn, uid), uid)).fetchone()
    return {**suggest_input(conn, user, suggested=True), "total": total, "has_tasks_list": tasks is not None}


# --- errors -------------------------------------------------------------------


class Bad(Exception):
    """The request itself is wrong, whatever the data: 422."""


class Refused(Exception):
    """Not possible as things are now: 422 in the check, 409 when carrying it out."""


class Gone(Exception):
    """No such task or event for this user: 404 in the check, 409 when carrying it out."""


# --- times --------------------------------------------------------------------

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_day(v, name: str) -> date:
    try:
        if not isinstance(v, str) or not _DAY.match(v):
            raise ValueError
        d = date.fromisoformat(v)
        if not 2000 <= d.year <= 2100:
            raise ValueError
    except ValueError:
        raise Bad(f"{name} must be a date, YYYY-MM-DD") from None
    return d


def parse_time(v, name: str) -> str:
    """A time with a UTC offset, to the minute, in the stored form ("…Z")."""
    try:
        if not isinstance(v, str) or len(v) > 40 or _DAY.match(v):
            raise ValueError
        t = datetime.fromisoformat(v)
        if t.tzinfo is None or not 2000 <= t.year <= 2100:
            raise ValueError
    except ValueError:
        raise Bad(f"{name} must be a time with a UTC offset, like 2026-12-15T10:00:00+01:00") from None
    return utc_str(t.replace(second=0, microsecond=0))


def utc_str(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_time(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def add_days(s: str, n: int) -> str:
    return (date.fromisoformat(s) + timedelta(days=n)).isoformat()


# --- text for people ------------------------------------------------------------

# Characters that reorder text on screen; dropped from what the assistant writes and from summaries.
_BIDI = dict.fromkeys([0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)])


def clean_text(v, name: str, limit: int, one_line: bool = False) -> str:
    """Text to store: no control, bidi or broken characters (line breaks and tabs stay unless `one_line`)."""
    if not isinstance(v, str):
        raise Bad(f"{name} must be text")
    v = v.replace("\r\n", "\n").replace("\r", "\n").translate(_BIDI)
    v = "".join(c for c in v if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cs"))
    v = " ".join(v.split()) if one_line else v.strip()
    if len(v) > limit:
        raise Bad(f"{name} has {len(v)} characters, the limit is {limit}")
    return v


def quote(v: str | None) -> str:
    """Somebody's text inside a summary: on one line, without invisible characters, between straight quotes that
    the text itself cannot contain, cut at QUOTE characters with a mark."""
    s = re.sub(r"\r\n|[\n\r\v\f\x85  ]", " ⏎ ", (v or "").strip())
    s = "".join(" " if c == "\t" or unicodedata.category(c) == "Zs" else c
                for c in s if c == "\t" or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn"))
    s = re.sub(" {2,}", " ", s).replace("'", "’").strip()
    if not s:
        return "(empty)"
    return f"'{s}'" if len(s) <= QUOTE else f"'{s[:QUOTE].rstrip()}…' (cut, {len(s) - QUOTE} more characters)"


def plural(n: int, one: str) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {one}s"


def some(names: list[str], limit: int = 5) -> str:
    shown = ", ".join(names[:limit])
    return f"{shown} and {len(names) - limit} more" if len(names) > limit else shown


def say_day(d: date | str | None) -> str:
    if d is None:
        return "(none)"
    d = date.fromisoformat(d) if isinstance(d, str) else d
    year = "" if d.year == datetime.now(repeat.tz()).year else f" {d.year}"
    return f"{d:%a} {d.day} {d:%b}{year}"


def say_clock(t: datetime) -> str:
    return f"{t.hour}:{t:%M}"


def say_time(s: str | None) -> str:
    if s is None:
        return "(none)"
    t = utc_time(s).astimezone(repeat.tz())
    return f"{say_day(t.date())} {say_clock(t)}"


def say_span(start: str, end: str, all_day: bool, clock_only: bool = False) -> str:
    if all_day:
        last = add_days(end, -1)
        return f"{say_day(start)}{f' - {say_day(last)}' if last > start else ''} (all day)"
    a, b = (utc_time(x).astimezone(repeat.tz()) for x in (start, end))
    tail = "" if end <= start else f"-{say_clock(b)}" if a.date() == b.date() else f" - {say_day(b.date())} {say_clock(b)}"
    return f"{'' if clock_only else say_day(a.date()) + ' '}{say_clock(a)}{tail}"


def names_of(conn: sqlite3.Connection, ids: list[int], me: int) -> list[str]:
    rows = {r["id"]: r for r in conn.execute("SELECT id, username, display_name FROM users")}
    return [rows[i]["display_name"] or rows[i]["username"] for i in ids if i != me and i in rows]


# --- reading tasks ----------------------------------------------------------------


class Tasks:
    """The user's live items with what is needed to describe them."""

    def __init__(self, conn: sqlite3.Connection, user: sqlite3.Row):
        self.conn, self.user, uid = conn, user, user["id"]
        self.inbox, self.tasks = db.inbox_of(conn, uid), db.tasks_of(conn, uid)
        self.own = {x for x in (self.inbox, self.tasks) if x}
        self.lists = {r["id"]: r for r in conn.execute(
            "SELECT l.* FROM lists l JOIN list_members m ON m.list_id = l.id WHERE m.user_id = ? AND l.deleted = 0 "
            "ORDER BY l.position, l.id", (uid,))}
        self.items = {r["id"]: r for r in conn.execute(
            "SELECT i.* FROM items i JOIN list_members m ON m.list_id = i.list_id JOIN lists l ON l.id = i.list_id "
            "WHERE m.user_id = ? AND i.deleted = 0 AND l.deleted = 0 ORDER BY i.position, i.id", (uid,))}
        self.focus = [r["id"] for r in sync.focus_items(conn, uid) if r["id"] in self.items]
        self.areas = {a["key"]: a["name"] for a in db.areas_of(user)}
        self.kids: dict[str, list[sqlite3.Row]] = {}
        for r in self.items.values():
            if r["parent_id"] in self.items:
                self.kids.setdefault(r["parent_id"], []).append(r)

    def steps(self, r, is_open: bool = True) -> list[sqlite3.Row]:
        return [k for k in self.kids.get(r["id"], []) if bool(k["done"]) != is_open]

    def parent(self, r) -> sqlite3.Row | None:
        return self.items.get(r["parent_id"]) if r["parent_id"] else None

    def is_project(self, r) -> bool:
        return r["parent_id"] is None and r["list_id"] in self.own and (r["kind"] == "project" or r["id"] in self.kids)

    def title(self, r) -> str:
        return (r["name"] or r["text"]) if self.is_project(r) else r["text"]

    def next_steps(self, p) -> list[sqlite3.Row]:
        todo = [k for k in self.steps(p) if k["state"] == "normal"]
        return todo if p["parallel"] else todo[:1]

    def is_task(self, r) -> bool:
        """An open task of a task list that is not out of sight (Later, or a step of a project in Later)."""
        p = self.parent(r)
        return (not r["done"] and r["kind"] != "reference" and self.lists[r["list_id"]]["kind"] == "tasks"
                and r["state"] != "later" and not (p and (p["state"] == "later" or p["done"])))

    def projects(self) -> list[sqlite3.Row]:
        return [r for r in self.items.values() if not r["done"] and self.is_project(r)]

    def json(self, r) -> dict:
        p, zone = self.parent(r), repeat.tz()
        local = lambda s: utc_time(s).astimezone(zone).isoformat() if s else None  # noqa: E731
        out = {
            "id": r["id"],
            "text": self.title(r),
            "kind": "project" if self.is_project(r) else "reference" if r["kind"] == "reference" else "task",
            **cut_notes(r["notes"]),
            "due": r["due"],
            "remind_at": local(r["remind_at"]),
            "repeat": r["repeat"],
            "state": r["state"],
            "waiting_for": r["waiting_for"],
            "state_date": r["state_date"],
            "focus": r["id"] in self.focus,
            "done": bool(r["done"]),
            "done_at": datetime.fromtimestamp(r["done_at"] / 1000, zone).isoformat(timespec="seconds")
            if r["done"] and r["done_at"] else None,
            "area": self.areas.get(r["area"]),
            "list_id": r["list_id"],
            "list": self.lists[r["list_id"]]["name"],
            "project_id": p["id"] if p else None,
            "project": self.title(p) if p else None,
        }
        if r["id"] in self.kids:
            out["steps_open"], out["steps_done"] = len(self.steps(r)), len(self.steps(r, False))
        return out


def cut_notes(notes: str | None) -> dict:
    notes = notes or ""
    return {"notes": notes} if len(notes) <= READ_NOTES else {"notes": notes[:READ_NOTES], "notes_cut": True}


# --- reading events ---------------------------------------------------------------


def calendars_of(conn: sqlite3.Connection, uid: int) -> dict[str, sqlite3.Row]:
    return {r["id"]: r for r in conn.execute(
        "SELECT c.*, m.hidden AS my_hidden FROM calendars c JOIN cal_members m ON m.calendar_id = c.id "
        "WHERE m.user_id = ? AND c.deleted = 0 ORDER BY c.name, c.id", (uid,))}


def can_change(cal) -> bool:
    return bool(cal["writable"]) and (cal["kind"] == "local" or cal["kind"] in WRITE_KINDS)


def default_calendar(cals: dict[str, sqlite3.Row], uid: int) -> sqlite3.Row | None:
    """Where a new event goes when no calendar is named: the user's own first, as in the calendar app."""
    ok = [c for c in cals.values() if can_change(c)]
    return next((c for c in ok if not c["my_hidden"] and c["owner"] == uid), None) or next(
        (c for c in ok if not c["my_hidden"]), None)


def zone_of(ev) -> ZoneInfo:
    return cal_reminders._zone(ev["tz"], repeat.tz())


def occ_day(master, occ: str) -> str:
    """The date of an occurrence in the zone of its series; `occ` is its original start."""
    return occ if master["all_day"] else utc_time(occ).astimezone(zone_of(master)).date().isoformat()


def occ_end(ev, start: str) -> str:
    if ev["all_day"]:
        n = (date.fromisoformat(ev["dt_end"]) - date.fromisoformat(ev["dt_start"])).days
        return add_days(start, max(1, n))
    return utc_str(utc_time(start) + max(timedelta(0), utc_time(ev["dt_end"]) - utc_time(ev["dt_start"])))


def local_master(conn: sqlite3.Connection, ev) -> sqlite3.Row | None:
    """The repeating local event that `ev` is a changed occurrence of."""
    if not ev["series_id"] or not ev["occurrence_start"]:
        return None
    return conn.execute(
        "SELECT e.* FROM events e JOIN calendars c ON c.id = e.calendar_id "
        "WHERE e.id = ? AND e.deleted = 0 AND e.repeat IS NOT NULL AND c.kind = 'local'", (ev["series_id"],)).fetchone()


def read_events(conn: sqlite3.Connection, cals: dict[str, sqlite3.Row], first: date, last: date) -> list[dict]:
    """Events that touch the days first..last in the user's zone, repeats expanded, sorted by start."""
    shown = [c for c in cals.values() if not c["my_hidden"]]
    if not shown:
        return []
    zone = repeat.tz()
    lo = datetime(first.year, first.month, first.day, tzinfo=zone)
    after = last + timedelta(days=1)
    hi = datetime(after.year, after.month, after.day, tzinfo=zone)
    rows = conn.execute(
        f"SELECT * FROM events WHERE deleted = 0 AND calendar_id IN ({','.join('?' * len(shown))}) "
        "AND (repeat IS NOT NULL OR (dt_start <= ? AND dt_end >= ?))",
        (*(c["id"] for c in shown), (after + timedelta(days=1)).isoformat(), (first - timedelta(days=1)).isoformat()),
    ).fetchall()
    changed = {(r["series_id"], r["occurrence_start"]) for r in conn.execute(
        "SELECT series_id, occurrence_start FROM events WHERE deleted = 0 AND series_id IS NOT NULL AND occurrence_start IS NOT NULL")}
    found = []
    for r in rows:
        cal = cals[r["calendar_id"]]
        if not r["repeat"]:
            master = local_master(conn, r) if cal["kind"] == "local" else None
            series = (f"series:{master['id']}@{occ_day(master, r['occurrence_start'])}" if master
                      else f"series:{r['id']}" if r["series_id"] and cal["kind"] != "local" else None)
            found.append((r, r["id"], series, r["dt_start"], r["dt_end"]))
            continue
        back = (utc_time(r["dt_end"]) - utc_time(r["dt_start"])) if not r["all_day"] else (
            date.fromisoformat(r["dt_end"]) - date.fromisoformat(r["dt_start"]))
        for key, _start, _, _ in cal_reminders.occurrences(r, lo - max(back, timedelta(0)) - timedelta(days=1), hi, zone):
            if (r["id"], key) not in changed:
                oid = f"{r['id']}@{occ_day(r, key)}"
                found.append((r, oid, f"series:{oid}", key, occ_end(r, key)))
    out = []
    for r, oid, series, start, end in found:
        if r["all_day"]:
            a, b = start, max(add_days(end, -1), start)  # the last day, not the day after
            if a > last.isoformat() or b < first.isoformat():
                continue
            order = (a, 0, a)
        else:
            ta, tb = utc_time(start).astimezone(zone), utc_time(end).astimezone(zone)
            if ta >= hi or (tb <= lo and not (ta == tb == lo)):
                continue
            a, b = ta.isoformat(), tb.isoformat()
            order = (ta.date().isoformat(), 1, utc_str(ta))
        cal = cals[r["calendar_id"]]
        guests = json.loads(r["attendees"]) if r["attendees"] else []
        out.append((order, {
            "id": oid,
            "series_id": series,
            "title": r["title"],
            "start": a,
            "end": b,
            "all_day": bool(r["all_day"]),
            "location": r["location"],
            **cut_notes(r["notes"]),
            "meeting_url": r["meeting_url"],
            "guests": [{"name": g.get("name"), "email": g["email"], "status": g.get("status")} for g in guests[:MAX_GUESTS]],
            "calendar_id": cal["id"],
            "calendar": cal["name"],
            "can_change": can_change(cal),
        }))
    out.sort(key=lambda x: (x[0], x[1]["title"]))
    return [e for _, e in out]


# --- planning a change --------------------------------------------------------------

KINDS = ("task_update", "task_done", "task_delete", "project_create", "list_create", "event_create", "event_update", "event_delete")
TASK_FIELDS = ("text", "notes", "due", "remind_at", "state", "waiting_for", "state_date", "focus", "list_id", "project_id", "first",
               "area", "type")
PROJECT_FIELDS = ("name", "goal", "area", "steps", "focus")
LIST_FIELDS = ("name", "kind")
LIST_KINDS = {"tasks": "task list", "shopping": "shopping list"}
MAX_NEW_STEPS = 10
EVENT_FIELDS = ("title", "start", "end", "all_day", "location", "notes", "calendar_id")
STATE_NAMES = {"normal": "to do", "waiting": "waiting", "later": "later"}

# Values in a plan that are known only when it is carried out; `carry_out` fills them in. They are tuples, so no id can
# be mistaken for one, and the check and the carrying out give the same plan.
TASKS = ("tasks list",)  # the user's Tasks list, made when it is not there yet
FIRST, LAST = ("first",), ("last",)  # position: before the open steps of its project, or after all of them


def new_id(n: int) -> tuple:
    """The id of the n-th row a plan makes; 0 is the one the change is about."""
    return "new", n


@dataclass
class Plan:
    summary: str
    ops: list[tuple[str, Any, dict]]  # (entity, id, new_id(n), or None for a new event, fields)
    target_id: str | None
    seen: Any = None  # the data the plan was made from
    floor: int = 0  # newest field stamp of the rows it writes: ours must be above it

    def rev(self, kind: str) -> int:
        """A number that changes when the sentence, the writes or the data behind them change (fits a JS number)."""
        raw = json.dumps([kind, self.target_id, self.summary, self.ops, self.seen], sort_keys=True, ensure_ascii=True)
        return int(hashlib.sha256(raw.encode()).hexdigest()[:13], 16)


def content(row, *skip: str) -> dict:
    """A row without what changes on its own: revision, stamps, order, provider bookkeeping."""
    drop = {"rev", "field_ts", "position", "suggestion", "woke_at", "reminded_at", "ext_id", "remote", "push", "push_error",
            "push_tries", "push_next", *skip}
    return {k: row[k] for k in row.keys() if k not in drop}


def newest(*rows) -> int:
    return max((v for r in rows for v in db.field_ts_of(r).values() if isinstance(v, int)), default=0)


def check_fields(fields: dict, allowed: tuple[str, ...]) -> None:
    unknown = [k for k in fields if k not in allowed]
    if unknown:
        raise Bad(f"unknown field {quote(str(unknown[0])[:60])}; possible: {', '.join(allowed)}")


def plan_change(conn: sqlite3.Connection, user: sqlite3.Row, kind: str, target_id: str | None, fields: dict | None) -> Plan:
    """What a change would write and the sentence that says so. Writes nothing. Raises Bad, Refused or Gone."""
    if kind not in KINDS:
        raise Bad(f"kind must be one of {', '.join(KINDS)}")
    fields = fields or {}
    if kind in ("event_create", "list_create"):
        if target_id:
            raise Bad(f"{kind} takes no target_id")
    elif not target_id and kind != "project_create":
        raise Bad("target_id is required")
    if kind in ("task_update", "event_update", "event_create", "project_create", "list_create"):
        if not fields:
            raise Bad("fields is required")
    elif fields:
        raise Bad(f"{kind} takes no fields")
    if target_id is not None and any(unicodedata.category(c) == "Cs" for c in target_id):
        raise Bad("target_id is not valid text")
    if kind == "list_create":
        return plan_list_create(conn, user, fields)
    if kind.startswith("task_") or kind == "project_create":
        t = Tasks(conn, user)
        if not target_id:
            return plan_project_create(t, None, fields)
        row = t.items.get(target_id)
        if row is None:
            raise Gone("there is no such task any more")
        if kind == "project_create":
            return plan_project_create(t, row, fields)
        if kind == "task_update":
            return plan_task_update(t, row, fields)
        return plan_task_done(t, row) if kind == "task_done" else plan_task_delete(t, row)
    if kind == "event_create":
        return plan_event_create(conn, user, fields)
    ev = find_event(conn, user, target_id)
    return plan_event_update(ev, fields) if kind == "event_update" else plan_event_delete(ev)


# Tasks


def task_tail(t: Tasks, row) -> str:
    """Who else sees the change."""
    others = names_of(t.conn, db.members_of(t.conn, row["list_id"]), t.user["id"])
    if not others:
        return ""
    return f". The list {quote(t.lists[row['list_id']]['name'])} is shared with {some([quote(n) for n in others])}"


def task_name(t: Tasks, row) -> str:
    p = t.parent(row)
    return quote(t.title(row)) + (f" (a step of {quote(t.title(p))})" if p else "")


def task_word(t: Tasks, row) -> str:
    if t.is_project(row):
        return "project"
    if row["kind"] == "reference":
        return "reference note"
    return "task" if t.lists[row["list_id"]]["kind"] == "tasks" else "item"


def task_seen(t: Tasks, row) -> list:
    return [content(row), row["id"] in t.focus, [[k["id"], k["done"]] for k in t.kids.get(row["id"], [])]]


@dataclass
class Place:
    """A list a task is in or goes to."""

    key: Any  # its id, or TASKS
    name: str
    kind: str
    own: bool  # the user's Inbox or Tasks list
    text: str  # in a sentence
    others: list[int]  # its other members

    def seen(self) -> list:
        return [self.key, self.name, self.kind, self.others]


def list_place(t: Tasks, lid) -> Place:
    me = t.user["id"]
    others = lambda i: [u for u in db.members_of(t.conn, i) if u != me]  # noqa: E731
    if lid == TASKS or (lid is not None and lid == t.tasks):
        if t.tasks in t.lists:
            return Place(TASKS, t.lists[t.tasks]["name"], "tasks", True, "Tasks", others(t.tasks))
        name = db.tasks_name(t.user["display_name"]) if t.user["owner_id"] else "Tasks"
        return Place(TASKS, name, "tasks", True, "Tasks", owners_of(t.conn, t.user))
    li = t.lists.get(lid)
    if li is None:
        raise Refused("there is no such list")
    inbox = lid == t.inbox
    return Place(lid, li["name"], li["kind"], inbox, "Inbox" if inbox else f"the list {quote(li['name'])}", others(lid))


def owners_of(conn: sqlite3.Connection, user: sqlite3.Row) -> list[int]:
    """Who becomes a member of every new list of this user (`db.add_list_member`)."""
    out, up = [], user["owner_id"]
    while up is not None and up not in (*out, user["id"]):
        out.append(up)
        up = conn.execute("SELECT owner_id FROM users WHERE id = ?", (up,)).fetchone()[0]
    return sorted(out)


def dest_tail(t: Tasks, src: Place | None, dest: Place, notes: bool = False) -> str:
    """Who sees the task where it goes, and which of them did not see it before."""
    if not dest.others or (src and src.key == dest.key):
        return ""
    names = lambda ids: some([quote(n) for n in names_of(t.conn, ids, t.user["id"])])  # noqa: E731
    fresh = [u for u in dest.others if not src or u not in src.others]
    out, sees = f". The list {quote(dest.name)} is shared with {names(dest.others)}", f"will now see it{' and its notes' if notes else ''}"
    if not fresh:
        return out
    return f"{out}, who {sees}" if len(fresh) == len(dest.others) else f"{out}; {names(fresh)} {sees}"


def destination(t: Tasks, row, f: dict, src: Place) -> tuple[Place, sqlite3.Row | None]:
    """The list a task goes to, and the project it is a step of there. Without a move: where it is now."""
    parent, name, to = t.parent(row), quote(t.title(row)), f.get("project_id")
    if "list_id" in f and "project_id" in f:
        raise Bad("list_id and project_id cannot go together")
    if "first" in f:
        if to is None:
            raise Bad("first needs project_id")
        if not isinstance(f["first"], bool):
            raise Bad("first must be true or false")
    if "type" in f and f["type"] not in ("task", "reference"):
        raise Bad("type must be one of task, reference")
    for k in ("list_id", "project_id"):
        if k in f and not isinstance(f[k], str) and not (k == "project_id" and to is None):
            raise Bad(f"{k} must be text")
    has_steps = t.is_project(row) or row["id"] in t.kids
    place = src
    if "list_id" in f:
        place, parent = list_place(t, {"tasks": TASKS, "inbox": t.inbox}.get(f["list_id"], f["list_id"])), None
    elif to is not None:
        p = t.items.get(to)
        if p is None:
            raise Refused("there is no such project")
        if not t.is_project(p):
            raise Refused(f"{quote(t.title(p))} is not a project")
        if p["done"]:
            raise Refused(f"the project {quote(t.title(p))} is done")
        if row["done"]:
            raise Refused(f"{name} is already done, so it cannot become a step")
        if has_steps:
            raise Refused(f"{name} is a project or has steps of its own, so it cannot become a step")
        place, parent = list_place(t, p["list_id"]), p
    elif "project_id" in f and parent is not None:
        # Out of its project: a single task, as in the app. A subtask in another list stays in that list.
        place, parent = list_place(t, TASKS) if src.own else src, None
    if f.get("type") == "reference":
        if to is not None:
            raise Bad("a reference note cannot be a step of a project")
        if "list_id" in f and place.key != TASKS:
            raise Bad("a reference note goes to the Tasks list, not to another list")
        if row["done"]:
            raise Refused(f"{name} is already done")
        place, parent = list_place(t, TASKS), None
    if "type" in f and has_steps:
        raise Refused(f"{name} is a project or has steps of its own, so its type cannot change")
    return place, parent


def clean_area(t: Tasks, v) -> str | None:
    if v is not None and not isinstance(v, str):
        raise Bad("area must be text")
    if v is not None and v not in t.areas:
        raise Refused(f"there is no such area; possible: {', '.join(quote(k) for k in t.areas) or '(none)'}")
    return v


def need_focus_room(t: Tasks) -> None:
    limit = t.user["focus_limit"]
    if limit and len(t.focus) >= limit:
        raise Refused(f"Focus is full ({len(t.focus)} of {limit}): take another task out first")


def say_changes(t: Tasks, old: dict, new: dict, keys: tuple[str, ...]) -> list[str]:
    """"due date from … to …" for each of `keys` that changes."""
    date_word = {"waiting": "follow-up date", "later": "return date"}
    area = lambda v: quote(t.areas.get(v, v)) if v else "(none)"  # noqa: E731
    say = {
        "due": say_day, "remind_at": say_time, "state": lambda v: STATE_NAMES[v],
        "waiting_for": lambda v: quote(v) if v else "(nobody)", "state_date": say_day, "area": area,
    }
    label = {"due": "due date", "remind_at": "reminder", "waiting_for": "waiting for",
             "state_date": date_word.get(new["state"]) or date_word.get(old["state"])}
    return [f"{label.get(k, k)} from {say.get(k, quote)(old[k])} to {say.get(k, quote)(new[k])}"
            for k in keys if k in new and new[k] != old[k]]


def plan_task_update(t: Tasks, row, f: dict) -> Plan:
    check_fields(f, TASK_FIELDS)
    zone = repeat.tz()
    src, was_in = list_place(t, row["list_id"]), t.parent(row)
    dest, parent = destination(t, row, f, src)
    into = parent if f.get("project_id") is not None else None  # the project named in this change
    new_list, new_parent = dest.key != src.key, (parent and parent["id"]) != (was_in and was_in["id"])
    moved, steps = new_list or new_parent, t.kids.get(row["id"], [])
    project = t.is_project(row)
    stays_project = dest.own and (row["kind"] == "project" or bool(steps)) if moved else project
    title_key = "name" if stays_project else "text"  # a project shows its name
    old = {k: row[k] for k in ("due", "remind_at", "state", "waiting_for", "state_date", "area", "kind")}
    old[title_key], old["notes"] = (row["name"] or row["text"]) if stays_project else row["text"], row["notes"] or ""
    new = dict(old)
    if "text" in f:
        new[title_key] = clean_text(f["text"], "text", sync.MAX_NAME if stays_project else sync.MAX_TEXT, one_line=stays_project)
        if not new[title_key]:
            raise Bad("text must not be empty")
    if "notes" in f:
        new["notes"] = "" if f["notes"] is None else clean_text(f["notes"], "notes", sync.MAX_NOTES)
    if "due" in f:
        new["due"] = f["due"] and parse_day(f["due"], "due").isoformat()
    if "remind_at" in f:
        new["remind_at"] = f["remind_at"] and parse_time(f["remind_at"], "remind_at")
        if new["remind_at"] and new["remind_at"] != old["remind_at"] and utc_time(new["remind_at"]) <= datetime.now(UTC):
            raise Refused(f"the reminder time {say_time(new['remind_at'])} has passed")
    if "type" in f and f["type"] != ("reference" if row["kind"] == "reference" else "task"):
        new["kind"] = f["type"]
    elif into is not None and row["kind"] == "reference":
        new["kind"] = "task"  # a step is a task
    if "area" in f:
        if parent is not None:
            raise Refused("a step has the area of its project")
        if dest.kind != "tasks":
            raise Refused(f"{dest.text} is not a task list, so its items have no area")
        new["area"] = clean_area(t, f["area"])

    plain = dest.kind == "tasks" and new["kind"] != "reference"
    if not plain and {"state", "waiting_for", "state_date", "focus"} & f.keys():
        where = f" in {dest.text}" if moved else ""
        raise Refused(f"{quote(t.title(row))} is not a task{where}, so it has no state and no Focus")
    leaves = not plain and (moved or new["kind"] != old["kind"])
    if leaves:  # no states there: a waiting or later item would be out of sight
        new.update(state="normal", waiting_for=None, state_date=None)
    if "state" in f:
        if f["state"] not in sync.STATES:
            raise Bad(f"state must be one of {', '.join(sync.STATES)}")
        if f["state"] != old["state"]:
            new.update(state=f["state"], waiting_for=None, state_date=None)
    if "waiting_for" in f:
        who = None if f["waiting_for"] is None else clean_text(f["waiting_for"], "waiting_for", sync.MAX_WAITING_FOR, one_line=True)
        new["waiting_for"] = who or None
        if who and new["state"] != "waiting":
            raise Bad("waiting_for needs state 'waiting'")
    if "state_date" in f:
        new["state_date"] = f["state_date"] and parse_day(f["state_date"], "state_date").isoformat()
        if new["state_date"] and new["state"] == "normal":
            raise Bad("state_date needs state 'waiting' or 'later'")
        if new["state_date"] and new["state"] == "later" and new["state_date"] <= datetime.now(zone).date().isoformat():
            raise Refused("the return date of a later task must be after today")

    changed = {k: new[k] for k in new if new[k] != old[k]}
    in_focus = row["id"] in t.focus
    focus, project_focus = in_focus, False
    if "focus" in f:
        if not isinstance(f["focus"], bool):
            raise Bad("focus must be true or false")
        focus = f["focus"]
        if focus and into is not None:
            # As in Clarify, the Focus of a step is the Focus of its project.
            if new["state"] != "normal":
                raise Bad("a waiting or later task cannot be in Focus")
            if into["state"] != "normal":
                raise Refused(f"the project {quote(t.title(into))} is in state '{STATE_NAMES[into['state']]}', so it cannot be in Focus")
            focus, project_focus = in_focus, into["id"] not in t.focus
            if project_focus:
                need_focus_room(t)
        elif focus and not in_focus:
            if row["done"] or new["state"] != "normal":
                raise Refused("only an open task in state 'normal' can be in Focus")
            need_focus_room(t)
        elif focus and new["state"] != "normal":
            raise Bad("a waiting or later task cannot be in Focus")
    elif new["state"] != "normal" or leaves:
        focus = False

    first = False
    if into is not None:
        first = f.get("first", bool(new_parent and f.get("focus")))
        if first and new["state"] != "normal":
            raise Bad("only a task in state 'normal' can be the next action")
        if first and not new_parent:
            leading = t.steps(into)[:1] + ([] if into["parallel"] else t.next_steps(into))
            first = row["id"] not in [k["id"] for k in leading]  # it is there already
    if not changed and focus == in_focus and not (moved or first or project_focus):
        raise Bad("nothing would change: the task is already like that")

    parts = say_changes(t, old, new, (title_key,))
    if moved and project and not stays_project and "text" not in f and row["text"] != t.title(row):
        parts.append(f"there it shows as {quote(row['text'])}")  # only projects show a name
    if first and not new_parent:
        parts.append("put it first in its project" if into["parallel"] else "make it the next action of its project")
    if "kind" in changed:
        parts.append("make it a reference note" if new["kind"] == "reference" else "make it a task")
    parts += say_changes(t, old, new, ("state", "waiting_for", "state_date", "due", "remind_at", "area", "notes"))
    if focus != in_focus:
        parts.append("put it in Focus" if focus else "take it out of Focus")
    if project_focus:
        parts.append(f"put the project {quote(t.title(into))} in Focus")

    if new_list:
        changed["list_id"] = dest.key
    if new_parent or first:
        changed.update(parent_id=parent and parent["id"], position=FIRST if first else LAST)
    ops: list = [("item", row["id"], changed)] if changed else []
    if focus != in_focus and ("focus" in f or leaves):
        ops.append(("focus", row["id"], {"on": focus}))
    if project_focus:
        ops.append(("focus", into["id"], {"on": True}))
    seen: list = task_seen(t, row)
    if {"list_id", "project_id", "type"} & f.keys():
        seen = [seen, dest.seen(), [parent[k] for k in ("id", "name", "text", "state", "done", "parallel")] if parent else None]
    if moved:
        word = "the project " if project else "the reference note " if row["kind"] == "reference" else ""
        has = f" with its {plural(len(steps), 'step')}" if steps else ""
        out_of = f"the {task_word(t, was_in)} {quote(t.title(was_in))}" if was_in else src.text
        to = dest.text
        if parent is not None:
            someday = " (in Someday)" if parent["state"] == "later" else ""
            role = "its last step" if not first else "its first step" if parent["parallel"] else "its next action"
            to = f"the project {quote(t.title(parent))}{someday}, as {role}"
        head = f"Move {word}{quote(t.title(row))}{has} from {out_of} to {to}{'; ' if parts else ''}"
    else:
        head = f"Change the {task_word(t, row)} {task_name(t, row)}: "
    tail = task_tail(t, row) + dest_tail(t, src, dest, bool(new["notes"]))
    return Plan(f"{head}{'; '.join(parts)}{tail}", ops, row["id"], seen, newest(row))


def plan_project_create(t: Tasks, row, f: dict) -> Plan:
    """A new project in the Tasks list, or (with `row`) a task that becomes one, as in Clarify."""
    check_fields(f, PROJECT_FIELDS)
    if "name" not in f:
        raise Bad("name is required")
    name = clean_text(f["name"], "name", sync.MAX_NAME, one_line=True)
    if not name:
        raise Bad("name must not be empty")
    texts = f.get("steps")
    if texts is not None and not isinstance(texts, list):
        raise Bad("steps must be a list of texts")
    texts = [clean_text(x, "a step", sync.MAX_TEXT) for x in texts or []]
    if not all(texts):
        raise Bad("a step must not be empty")
    if len(texts) > MAX_NEW_STEPS:
        raise Bad(f"a project can get at most {MAX_NEW_STEPS} steps at once")
    if "focus" in f and not isinstance(f["focus"], bool):
        raise Bad("focus must be true or false")
    kids = t.kids.get(row["id"], []) if row else []
    if row is not None:
        said = quote(t.title(row))
        if t.is_project(row) and row["kind"] == "project":
            raise Refused(f"{said} is already a project")
        if row["done"]:
            raise Refused(f"{said} is already done")
        if t.parent(row):
            raise Refused(f"{task_name(t, row)} cannot become a project: take it out of its project first")
        if task_word(t, row) in ("item", "reference note"):
            raise Refused(f"{said} is not a task, so it cannot become a project")
    if not texts and not kids:
        raise Bad("a project needs at least one step: its next action")

    dest, src = list_place(t, TASKS), list_place(t, row["list_id"]) if row else None
    old = {k: row[k] for k in ("goal", "area", "state", "waiting_for", "state_date")} if row else {
        "goal": None, "area": None, "state": "normal", "waiting_for": None, "state_date": None}
    new = {**old, "state": "normal", "waiting_for": None, "state_date": None}
    if "goal" in f:
        new["goal"] = (None if f["goal"] is None else clean_text(f["goal"], "goal", sync.MAX_GOAL)) or None
    if "area" in f:
        new["area"] = clean_area(t, f["area"])
    changed = {k: new[k] for k in new if new[k] != old[k]}
    in_focus = row is not None and row["id"] in t.focus
    focus = f.get("focus", in_focus)
    if focus and not in_focus:
        need_focus_room(t)

    parts = []
    for k, text in (("goal", quote), ("area", lambda v: quote(t.areas[v]))):
        parts += say_changes(t, old, new, (k,)) if old[k] else [f"{k} {text(new[k])}"] if new[k] else []
    parts += say_changes(t, old, new, ("state", "waiting_for", "state_date"))
    if texts:
        parts.append(f"next action {quote(texts[0])}")
        if texts[1:]:
            parts.append(f"then {', '.join(quote(x) for x in texts[1:])}")
        if any(not k["done"] for k in kids):
            parts.append("these come before the steps it has")
    if focus != in_focus:
        parts.append("put it in Focus" if focus else "take it out of Focus")

    target = row["id"] if row else new_id(0)
    made = {"list_id": TASKS, "kind": "project", "name": name, **changed}
    if row is None:
        made |= {"text": name, "position": LAST}
    elif src.key == TASKS:
        del made["list_id"]
    ops: list = [("item", target, made)]
    new_steps = [("item", new_id(n), {"list_id": TASKS, "text": x, "parent_id": target, "position": FIRST if kids else LAST})
                 for n, x in enumerate(texts, 1)]
    ops += reversed(new_steps) if kids else new_steps  # each goes before the one added before it
    if focus != in_focus:
        ops.append(("focus", target, {"on": focus}))
    if row is None:
        head, tail = f"Create the project {quote(name)} in Tasks", dest_tail(t, None, dest)
    else:
        out_of = "" if src.key == TASKS else f" from {src.text}"
        has = f", with its {plural(len(kids), 'step')}" if kids else ""
        head = f"Turn the task {quote(t.title(row))}{out_of} into the project {quote(name)} in Tasks{has}"
        tail = task_tail(t, row) + dest_tail(t, src, dest, bool(row["notes"]))
    return Plan(f"{head}{': ' if parts else ''}{'; '.join(parts)}{tail}", ops, row["id"] if row else None,
                [task_seen(t, row) if row else None, dest.seen()], newest(row, *kids) if row else 0)


def plan_list_create(conn: sqlite3.Connection, user: sqlite3.Row, f: dict) -> Plan:
    check_fields(f, LIST_FIELDS)
    for k in LIST_FIELDS:
        if k not in f:
            raise Bad(f"{k} is required")
    name = clean_text(f["name"], "name", sync.MAX_LIST_NAME, one_line=True)
    if not name:
        raise Bad("name must not be empty")
    if not isinstance(f["kind"], str) or f["kind"] not in LIST_KINDS:
        raise Bad(f"kind must be one of {', '.join(LIST_KINDS)}")
    owners = owners_of(conn, user)  # they see every list of this user
    tail = f". It is shared with {some([quote(n) for n in names_of(conn, owners, user['id'])])}" if owners else ""
    return Plan(f"Create the {'' if owners else 'private '}{LIST_KINDS[f['kind']]} {quote(name)}{tail}",
                [("list", new_id(0), {"name": name, "kind": f["kind"]})], None, owners)


def plan_task_done(t: Tasks, row) -> Plan:
    name = task_name(t, row)
    if row["kind"] == "reference":
        raise Refused(f"{name} is a reference note, not a task")
    if row["done"]:
        raise Refused(f"{name} is already done")
    word = "the project " if t.is_project(row) else ""
    if row["repeat"] and t.lists[row["list_id"]]["kind"] == "tasks":
        # Ticking a repeating task keeps it open and moves it to the next time, as in the app.
        due, remind = repeat.next_occurrence(row["repeat"], row["due"], row["remind_at"])
        fields = {"due": due, **({"remind_at": remind} if row["remind_at"] else {})}
        return Plan(f"Mark {word}{name} as done (it repeats: next on {say_day(due)}){task_tail(t, row)}",
                    [("item", row["id"], fields)], row["id"], task_seen(t, row), newest(row))
    steps = t.steps(row)
    tail = f", with its {plural(len(steps), 'open step')}" if steps else ""
    return Plan(f"Mark {word}{name} as done{tail}{task_tail(t, row)}",
                [("item", r["id"], {"done": True}) for r in (row, *steps)], row["id"], task_seen(t, row), newest(row, *steps))


def plan_task_delete(t: Tasks, row) -> Plan:
    n_open, n_done = len(t.steps(row)), len(t.steps(row, False))
    steps = " and ".join(plural(n, f"{w} step") for n, w in ((n_open, "open"), (n_done, "done")) if n)
    tail = f" (has {steps})" if steps else ""
    if row["repeat"]:
        tail += " and all its repeats"
    return Plan(f"Delete the {task_word(t, row)} {task_name(t, row)}{tail}{task_tail(t, row)}",
                [("item", row["id"], {"deleted": True})], row["id"], task_seen(t, row),
                newest(row, *t.kids.get(row["id"], [])))


# Events


@dataclass
class Target:
    """The event a change is for. `row` is the stored row: for a local series the one row of all its events."""

    conn: sqlite3.Connection
    user: sqlite3.Row
    target_id: str
    row: sqlite3.Row
    cals: dict
    start: str  # of this event (stored form)
    end: str
    mode: str = "plain"  # plain | changed (a changed occurrence of a local series) | local_one | local_all | remote_one | remote_all
    occ: str | None = None  # original start of the occurrence, local series
    master: sqlite3.Row | None = None
    singles: list = field(default_factory=list)  # changed occurrences of a local series

    @property
    def cal(self):
        return self.cals[self.row["calendar_id"]]

    @property
    def whole(self) -> bool:
        return self.mode.endswith("_all")


def need_writable(cal) -> None:
    if can_change(cal):
        return
    why = {"ics": "a subscribed calendar", "outlook": "Outlook calendars can only be read here"}.get(
        cal["kind"], "the connected account does not allow changes")
    raise Refused(f"the calendar {quote(cal['name'])} is read-only ({why}): nothing can be changed in it")


def find_event(conn: sqlite3.Connection, user: sqlite3.Row, target_id: str) -> Target:
    """The event behind an id from /events: an event, one occurrence ("<id>@<date>"), or with "series:" in front
    all events of its series."""
    gone = Gone("there is no such event any more")
    cals = calendars_of(conn, user["id"])
    whole = target_id.startswith("series:")
    eid = target_id.removeprefix("series:")

    def load(i: str):
        r = conn.execute("SELECT * FROM events WHERE id = ? AND deleted = 0", (i,)).fetchone()
        return r if r is not None and r["calendar_id"] in cals else None

    def singles(m):
        return conn.execute("SELECT * FROM events WHERE series_id = ? AND calendar_id = ? AND occurrence_start IS NOT NULL "
                            "AND deleted = 0 ORDER BY id", (m["id"], m["calendar_id"])).fetchall()

    def target(r, start, end, mode, **kw):
        t = Target(conn, user, target_id, r, cals, start, end, mode, **kw)
        need_writable(t.cal)
        return t

    row = load(eid)
    if row is not None:
        local = cals[row["calendar_id"]]["kind"] == "local"
        if local and row["repeat"]:
            need_writable(cals[row["calendar_id"]])
            raise Bad("this event repeats: use the id of one event from the events list, or its series_id for all of them")
        if not local and row["series_id"]:
            return target(row, row["dt_start"], row["dt_end"], "remote_all" if whole else "remote_one")
        if whole:
            raise Bad("this event does not repeat: use its id, not a series_id")
        master = local_master(conn, row) if local else None
        return target(row, row["dt_start"], row["dt_end"], "changed" if master else "plain", master=master,
                      occ=row["occurrence_start"] if master else None)
    eid, at, day = eid.rpartition("@")
    row = load(eid) if at and _DAY.match(day) else None
    if row is None or not row["repeat"] or cals[row["calendar_id"]]["kind"] != "local":
        raise gone
    try:
        d = date.fromisoformat(day)
        noon = datetime(d.year, d.month, d.day, 12, tzinfo=zone_of(row))
        occ = next((k for k, *_ in cal_reminders.occurrences(row, noon - timedelta(days=1), noon + timedelta(days=1), repeat.tz())
                    if occ_day(row, k) == day), None)
    except (ValueError, OverflowError):
        raise gone from None
    own = singles(row)
    if occ is None or (not whole and any(s["occurrence_start"] == occ for s in own)):
        raise gone
    return target(row, occ, occ_end(row, occ), "local_all" if whole else "local_one", occ=occ, singles=own)


def event_tail(t: Target, dest=None) -> str:
    """Which events of a series, and who else is affected."""
    out = ""
    if t.mode in ("changed", "local_one", "remote_one"):
        out += ". Only this one event of the repeating series"
    out += calendar_tail(t.conn, t.user, t.cal)
    if dest is not None and dest["id"] != t.cal["id"]:
        out += calendar_tail(t.conn, t.user, dest)
    guests = json.loads(t.row["attendees"]) if t.row["attendees"] else []
    if guests:
        out += f". It has {plural(len(guests), 'guest')}: {some([quote(g.get('name') or g['email']) for g in guests])}"
    return out


def calendar_tail(conn, user, cal) -> str:
    others = names_of(conn, cdb.members_of(conn, cal["id"]), user["id"])
    return f". The calendar {quote(cal['name'])} is shared with {some([quote(n) for n in others])}" if others else ""


def event_times(f: dict, all_day: bool, old: tuple[str, str, bool] | None) -> tuple[str, str]:
    """Stored start and end from the fields. `end` of an all-day event is its last day here, the day after in the
    database. With only a new start the event keeps its length."""
    for k in ("start", "end"):
        if k in f and f[k] is None:
            raise Bad(f"{k} cannot be cleared")
    if old is not None and old[2] != all_day:
        old = None  # from timed to all day or back: the old times say nothing
        if "start" not in f:
            raise Bad("changing all_day needs start and end")
    if all_day:
        if any(k in f and not (isinstance(f[k], str) and _DAY.match(f[k])) for k in ("start", "end")):
            raise Bad("start and end of an all-day event are dates, YYYY-MM-DD")
        get = lambda k: parse_day(f[k], k).isoformat()  # noqa: E731
    else:
        if any(k in f and isinstance(f[k], str) and _DAY.match(f[k]) for k in ("start", "end")):
            raise Bad("start and end need a time; for an all-day event also send all_day: true")
        get = lambda k: parse_time(f[k], k)  # noqa: E731
    start = get("start") if "start" in f else old[0]
    if "end" in f:
        end = add_days(get("end"), 1) if all_day else get("end")
    elif old is not None:
        end = cal_sync.time_shift(old[1], cal_sync.time_span(old[0], start, all_day), all_day)
    elif all_day:
        end = add_days(start, 1)
    else:
        raise Bad("end is required")
    if end <= start and not (old and (start, end) == old[:2]):
        raise Bad("the event ends before it starts" if all_day else "end must be after start")
    if cal_sync.time_span(start, end, all_day) > MAX_SPAN_DAYS * (1 if all_day else 86400):
        raise Bad(f"an event can last at most {MAX_SPAN_DAYS} days")
    return start, end


def event_texts(f: dict) -> dict:
    out = {}
    if "title" in f:
        out["title"] = clean_text(f["title"], "title", MAX_TITLE, one_line=True)
        if not out["title"]:
            raise Bad("title must not be empty")
    for k, limit in (("location", MAX_LOCATION), ("notes", sync.MAX_NOTES)):
        if k in f:
            out[k] = "" if f[k] is None else clean_text(f[k], k, limit, one_line=k == "location")
    if "all_day" in f and not isinstance(f["all_day"], bool):
        raise Bad("all_day must be true or false")
    return out


def pick_calendar(cals: dict, cal_id) -> sqlite3.Row:
    cal = cals.get(cal_id) if isinstance(cal_id, str) else None
    if cal is None:
        raise Refused("there is no such calendar")
    need_writable(cal)
    return cal


def plan_event_create(conn, user, f: dict) -> Plan:
    check_fields(f, EVENT_FIELDS)
    new = event_texts(f)
    for k in ("title", "start", "end"):
        if k not in f and not (k == "end" and (f.get("all_day") or _DAY.match(str(f.get("start"))))):
            raise Bad(f"{k} is required")
    all_day = f.get("all_day", bool(isinstance(f["start"], str) and _DAY.match(f["start"])))
    start, end = event_times(f, all_day, None)
    cals = calendars_of(conn, user["id"])
    if f.get("calendar_id") is None:
        cal = default_calendar(cals, user["id"])
        if cal is None:
            raise Refused("there is no calendar to add events to")
    else:
        cal = pick_calendar(cals, f["calendar_id"])
    fields = {"title": new["title"], "start": start, "end": end, "all_day": all_day, "calendar_id": cal["id"],
              "location": new.get("location", ""), "notes": new.get("notes", ""), "tz": repeat.tz().key}
    extra = "".join(f"; {k} {quote(new[k])}" for k in ("location", "notes") if new.get(k))
    return Plan(f"Add the event {quote(new['title'])} on {say_span(start, end, all_day)} to the calendar {quote(cal['name'])}"
                f"{extra}{calendar_tail(conn, user, cal)}", [("event", None, fields)], None, cal["id"])


def event_seen(t: Target) -> list:
    return [content(t.row), [content(s) for s in t.singles], t.occ]


def plan_event_update(t: Target, f: dict) -> Plan:
    check_fields(f, EVENT_FIELDS)
    row, zone = t.row, repeat.tz()
    was_all_day = bool(row["all_day"])
    old = {"title": row["title"], "location": row["location"], "notes": row["notes"], "calendar_id": row["calendar_id"],
           "all_day": was_all_day, "start": t.start, "end": t.end}
    new = {**old, **event_texts(f)}
    new["all_day"] = f.get("all_day", was_all_day)
    if {"start", "end"} & f.keys() or new["all_day"] != was_all_day:
        new["start"], new["end"] = event_times(f, new["all_day"], (t.start, t.end, was_all_day))
    dest = t.cal
    if "calendar_id" in f and f["calendar_id"] != row["calendar_id"]:
        dest = pick_calendar(t.cals, f["calendar_id"])
        if t.mode in ("changed", "local_one", "remote_one"):
            raise Refused("one event of a repeating series cannot move to another calendar, only the whole series")
        new["calendar_id"] = dest["id"]
    changed = {k: new[k] for k in new if new[k] != old[k]}
    if not changed:
        raise Bad("nothing would change: the event is already like that")
    timed = {"all_day", "start", "end"} & changed.keys()
    if t.whole and timed:
        if "all_day" in changed:
            raise Refused("a whole repeating series cannot change between all-day and timed here")
        z = zone_of(row)
        day_of = lambda s: s if was_all_day else utc_time(s).astimezone(z).date().isoformat()  # noqa: E731
        if day_of(new["start"]) != day_of(t.start):
            raise Refused("a whole repeating series can change its time of day here, not its day; "
                          "move one event, or change the series in the calendar app")
    if "all_day" in changed and not new["all_day"]:
        changed["tz"] = zone.key  # it had no meaningful zone as an all-day event

    parts = []
    if timed:
        clock = t.whole and not was_all_day
        parts.append(f"from {say_span(t.start, t.end, was_all_day, clock)} to {say_span(new['start'], new['end'], new['all_day'], clock)}")
    move = bool(timed) and "start" in changed and len(changed.keys() - {"all_day", "start", "end", "tz"}) == 0
    if timed and not move:
        parts[0] = "time " + parts[0]
    parts += [f"{k} from {quote(old[k])} to {quote(new[k])}" for k in ("title", "location", "notes") if k in changed]
    if "calendar_id" in changed:
        parts.append(f"calendar from {quote(t.cal['name'])} to {quote(dest['name'])}")
    name = ("all events of the repeating series " if t.whole else "") + quote(row["title"])
    if not t.whole and not timed:
        name += f" on {say_span(t.start, t.end, was_all_day)}"
    summary = f"Move {name} {parts[0]}" if move else f"Change {name}: {'; '.join(parts)}"
    if t.whole:
        summary += ", past ones too"
        if t.singles:
            summary += f". {plural(len(t.singles), 'event')} changed on {'its' if len(t.singles) == 1 else 'their'} own stay as they are"
    return Plan(summary + event_tail(t, dest), update_ops(t, changed, new), t.target_id, event_seen(t), newest_of_series(t))


def newest_of_series(t: Target) -> int:
    rows = [t.row, *t.singles]
    if t.master is not None:
        rows.append(t.master)
    if t.mode == "remote_all":
        rows += t.conn.execute("SELECT * FROM events WHERE calendar_id = ? AND series_id = ? AND deleted = 0",
                               (t.row["calendar_id"], t.row["series_id"])).fetchall()
    return newest(*rows)


def update_ops(t: Target, changed: dict, new: dict) -> list:
    row = t.row
    if t.mode in ("plain", "changed"):
        return [("event", row["id"], changed)]
    if t.mode in ("remote_one", "remote_all"):
        return [("event", row["id"], {**changed, "scope": "all" if t.whole else "one"})]
    if t.mode == "local_one":
        # A row of its own in place of this occurrence, like the calendar app does.
        return [("event", None, {**{k: new[k] for k in ("title", "all_day", "start", "end", "location", "notes", "calendar_id")},
                                 "tz": changed.get("tz") or row["tz"] or repeat.tz().key, "reminder": row["reminder"],
                                 "reminder_via": row["reminder_via"], "series_id": row["id"], "occurrence_start": t.occ})]
    ops, moved = [], {}
    main = {k: v for k, v in changed.items() if k not in ("start", "end")}
    if {"start", "end"} & changed.keys():
        z, all_day = zone_of(row), bool(row["all_day"])
        length = cal_sync.time_span(new["start"], new["end"], all_day)

        def shifted(start: str) -> str:  # same day, the new wall time (also across a change of summer time)
            if all_day:
                return start
            d, w = date.fromisoformat(occ_day(row, start)), utc_time(new["start"]).astimezone(z)
            return utc_str(datetime(d.year, d.month, d.day, w.hour, w.minute, tzinfo=z))

        main["start"] = shifted(row["dt_start"])
        main["end"] = cal_sync.time_shift(main["start"], length, all_day)
        # Events changed on their own point at the original start of their occurrence: it moves with the series.
        moved = {s["id"]: {"occurrence_start": shifted(s["occurrence_start"])} for s in t.singles if main["start"] != row["dt_start"]}
    if "calendar_id" in changed:
        moved = {s["id"]: {**moved.get(s["id"], {}), "calendar_id": changed["calendar_id"]} for s in t.singles}
    ops.append(("event", row["id"], main))
    return ops + [("event", i, v) for i, v in moved.items()]


def plan_event_delete(t: Target) -> Plan:
    row = t.row
    if t.whole:
        summary = f"Delete all events of the repeating series {quote(row['title'])}, past ones too"
    else:
        summary = f"Delete the event {quote(row['title'])} on {say_span(t.start, t.end, bool(row['all_day']))}"
    gone = {"deleted": True}
    if t.mode in ("local_one", "changed"):
        master = t.master if t.mode == "changed" else row
        ex, d = json.loads(master["exdates"]) if master["exdates"] else [], occ_day(master, t.occ)
        ops = [("event", master["id"], {"exdates": sorted({*ex, d})})]
        if t.mode == "changed":
            ops.append(("event", row["id"], gone))
    elif t.mode == "local_all":
        ops = [("event", r["id"], gone) for r in (row, *t.singles)]
    elif t.mode == "plain":
        ops = [("event", row["id"], gone)]
    else:
        ops = [("event", row["id"], {**gone, "scope": "all" if t.whole else "one"})]
    return Plan(summary + event_tail(t), ops, t.target_id, event_seen(t), newest_of_series(t))


# --- carrying it out ----------------------------------------------------------------


def step_position(conn: sqlite3.Connection, rid: str, parent: str | None, first: bool, ts: int) -> float:
    """Where a task goes among the steps of its project, as Clarify does it; `ts` for a single task."""
    steps = conn.execute("SELECT position, done FROM items WHERE parent_id = ? AND deleted = 0 AND id != ? ORDER BY position, id",
                         (parent, rid)).fetchall() if parent else []
    at = next((n for n, k in enumerate(steps) if not k["done"]), None)
    if first and at is not None:
        here = steps[at]["position"]
        between = (steps[at - 1]["position"] + here) / 2 if at else here
        return between if between < here else here - 1000
    return float(max([ts] + [k["position"] + 1000 for k in steps]))


def carry_out(conn: sqlite3.Connection, user: sqlite3.Row, plan: Plan) -> str | None:
    """Write a plan (inside a transaction); the id of the changed or new row. Refused when the app's own write path
    says no. Link titles are not fetched: that would let text written by the assistant open a web address."""
    uid, ts = user["id"], max(db.now_ms(), plan.floor + 1)
    target, made = plan.target_id, {}

    def real(v):
        """An id for a marker of a plan (TASKS, new_id); anything else as it is."""
        if v == TASKS:
            return db.ensure_tasks_list(conn, uid)
        return made.setdefault(v, str(uuid.uuid4())) if isinstance(v, tuple) and v[0] == "new" else v

    for entity, rid, fields in plan.ops:
        if rid is None:
            rid = target = str(uuid.uuid4())
        if rid == new_id(0):
            target = real(rid)
        rid = real(rid)
        if entity == "item":
            fields = {k: real(v) for k, v in fields.items()}
            if fields.get("position") in (FIRST, LAST):
                fields["position"] = step_position(conn, rid, fields.get("parent_id"), fields["position"] == FIRST, ts)
        if entity == "focus":
            prev = conn.execute("SELECT ts FROM item_focus WHERE user_id = ? AND item_id = ?", (uid, rid)).fetchone()
            sync.set_focus(conn, uid, rid, max(ts, (prev[0] if prev else 0) + 1), fields["on"])
            continue
        if fields.get("done"):
            fields = {**fields, "done_at": ts}
        change = {"entity": entity, "id": rid, "ts": ts, "fields": fields}
        reason = (sync.apply_change(conn, uid, change, fetch_titles=False) if entity in ("item", "list")
                  else cal_sync.apply_change(conn, uid, change))
        if reason:
            raise Refused(f"todo does not allow this: {reason}")
    return target


class _Undo(Exception):
    pass


def check_change(conn: sqlite3.Connection, user: sqlite3.Row, kind: str, target_id: str | None, fields: dict | None) -> dict:
    """`{summary, target_rev}`. The change is tried in a transaction that is rolled back, so what the app's own write
    path would refuse is refused here already."""
    out: dict = {}
    try:
        with db.tx(conn):
            plan = plan_change(conn, user, kind, target_id, fields)
            carry_out(conn, user, plan)
            out = {"summary": plan.summary, "target_rev": plan.rev(kind)}
            raise _Undo
    except _Undo:
        return out


def make_change(conn: sqlite3.Connection, user: sqlite3.Row, body: ChangeBody) -> dict:
    """Carry out a change once per id; a repeat gets the stored result. The lock of the transaction makes the second
    of two calls at once wait for the first."""
    request = hashlib.sha256(json.dumps([body.kind, body.target_id, body.fields or {}, body.target_rev], sort_keys=True)
                             .encode()).hexdigest()
    with db.tx(conn):
        old = conn.execute("SELECT * FROM bridge_changes WHERE user_id = ? AND id = ?", (user["id"], body.id)).fetchone()
        if old is not None:
            if old["request"] != request:
                raise HTTPException(409, "this id was already used for another change")
            return json.loads(old["result"])
        try:
            plan = plan_change(conn, user, body.kind, body.target_id, body.fields)
            if plan.rev(body.kind) != body.target_rev:
                what = {"event_create": "the calendar", "list_create": "who sees your lists",
                        "project_create": "it" if body.target_id else "your Tasks list"}.get(body.kind, "it")
                if body.kind == "task_update" and {"list_id", "project_id", "type"} & (body.fields or {}).keys():
                    what = "it, or the place it goes to,"
                raise HTTPException(409, f"{what} changed since you were asked; nothing was done. Now it would be: {plan.summary}")
            target = carry_out(conn, user, plan)
        except (Gone, Refused) as e:
            raise HTTPException(409, f"{e}; nothing was done") from None
        now = db.now_ms()
        result = {"id": body.id, "ok": True, "kind": body.kind, "summary": plan.summary, "target_id": target}
        conn.execute("INSERT INTO bridge_changes (user_id, id, request, result, created_at) VALUES (?,?,?,?,?)",
                     (user["id"], body.id, request, json.dumps(result, ensure_ascii=False), now))
        conn.execute("DELETE FROM bridge_changes WHERE created_at < ?", (now - KEEP_RESULTS_MS,))
    log.info("bridge: %s for user %d", body.kind, user["id"])
    return result


# --- endpoints ----------------------------------------------------------------------


class CheckBody(BaseModel):
    kind: StrictStr = Field(max_length=40)
    target_id: StrictStr | None = Field(default=None, max_length=2000)
    fields: dict[str, Any] | None = Field(default=None, max_length=20)


class ChangeBody(CheckBody):
    id: StrictStr = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    target_rev: StrictInt


class TaskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: StrictStr
    notes: StrictStr | None = None
    due: StrictStr | None = None
    remind_at: StrictStr | None = None


def build_router(db_path) -> APIRouter:
    calls, writes = gate.RateLimit(CALLS_PER_MIN, 60), gate.RateLimit(WRITES_PER_MIN, 60)

    def sign_in(authorization: str | None) -> sqlite3.Row:
        scheme, _, key = (authorization or "").partition(" ")
        conn = db.connect(db_path)
        try:
            user = user_for_key(conn, key.strip()) if scheme.lower() == "bearer" and key.strip() else None
        finally:
            conn.close()
        if user is None:
            raise HTTPException(401, "a bridge key is needed here")
        return user

    class BridgeRoute(APIRoute):
        """Every route of this router: not public, small bodies, a valid key, within the limits; all of it before
        the body is read."""

        def get_route_handler(self):
            handler = super().get_route_handler()

            async def guarded(request: Request):
                if request.scope.get("todo_public"):  # the allowlist in gate.py refuses it already
                    raise HTTPException(404, "not found")
                request.state.bridge_user = user = await run_in_threadpool(sign_in, request.headers.get("authorization"))
                key = str(user["id"])
                if not calls.allow(key) or (request.method != "GET" and not writes.allow(key)):
                    raise HTTPException(429, "too many requests, try again in a minute", headers={"Retry-After": "60"})
                length = request.headers.get("content-length")
                if "transfer-encoding" in request.headers:
                    raise HTTPException(411, "send the body with a Content-Length")
                if length is not None and (not length.isdecimal() or int(length) > MAX_BODY):
                    raise HTTPException(413, "too large")
                return await handler(request)

            return guarded

    r = APIRouter(prefix="/api/bridge", route_class=BridgeRoute)

    def me(request: Request) -> sqlite3.Row:
        return request.state.bridge_user

    def get_conn():
        conn = db.connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    def asked(fn, *args):
        """Run a read or a check; its errors as HTTP answers."""
        try:
            return fn(*args)
        except (Bad, Refused) as e:
            raise HTTPException(422, str(e)) from None
        except Gone as e:
            raise HTTPException(404, str(e)) from None

    @r.get("/ping")
    def ping(user=Depends(me)):
        return {"user": user["username"]}

    @r.get("/day")
    def day(date: str | None = None, user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        today = datetime.now(repeat.tz()).date()
        d = asked(parse_day, date, "date") if date else today
        ds, t, cals = d.isoformat(), Tasks(conn, user), calendars_of(conn, user["id"])
        tasks = [i for i in t.items.values() if t.is_task(i)]
        by_due = sorted((i for i in tasks if i["due"] and i["due"][:10] <= ds), key=lambda i: i["due"])
        waiting = sorted((i for i in tasks if i["state"] == "waiting" and i["state_date"] and i["state_date"] <= ds),
                         key=lambda i: i["state_date"])
        # Next actions as on the Next screen: steps of To do projects, then the single To do tasks of the Tasks list.
        projects = [p for p in t.projects() if p["state"] != "later"]
        nxt = [k for p in projects if p["state"] == "normal" for k in t.next_steps(p)]
        nxt += [i for i in tasks if i["list_id"] == t.tasks and i["state"] == "normal" and not i["parent_id"] and not t.is_project(i)]
        out = {
            "date": ds,
            "today": today.isoformat(),
            "timezone": repeat.tz().key,
            "events": read_events(conn, cals, d, d)[:MAX_EVENTS],
            "events_next_day": read_events(conn, cals, d + timedelta(days=1), d + timedelta(days=1))[:MAX_EVENTS],
            "overdue": [i for i in by_due if i["due"][:10] < ds],
            "due": [i for i in by_due if i["due"][:10] == ds],
            "focus": [t.items[i] for i in t.focus],
            "waiting": waiting,
            "next_actions": nxt,
        }
        groups = {"overdue": MAX_GROUP, "due": MAX_GROUP, "focus": MAX_GROUP, "waiting": MAX_GROUP, "next_actions": MAX_NEXT}
        out["totals"] = {k: len(out[k]) for k in groups}
        for k, limit in groups.items():
            out[k] = [t.json(i) for i in out[k][:limit]]
        out["projects_without_next_action"] = [{"id": p["id"], "name": t.title(p)} for p in projects if not t.next_steps(p)][:MAX_PROJECTS]
        out["inbox_count"] = sum(1 for i in t.items.values() if i["list_id"] == t.inbox and not i["done"] and not i["parent_id"])
        return out

    @r.get("/tasks")
    def tasks(q: str | None = None, state: str | None = None, project: str | None = None, done: bool = False,
              user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        if state is not None and state not in sync.STATES:
            raise HTTPException(422, f"state must be one of {', '.join(sync.STATES)}")
        if q is not None and len(q) > 200:
            raise HTTPException(422, "q has more than 200 characters")
        t = Tasks(conn, user)
        if project is not None and (project not in t.items or not t.is_project(t.items[project])):
            raise HTTPException(404, "there is no such project")
        words = (q or "").casefold().split()
        found = []
        for i in t.items.values():
            if bool(i["done"]) != done or (state and i["state"] != state) or (project and i["parent_id"] != project):
                continue
            text = " ".join(x for x in (i["text"], i["name"], i["notes"], i["waiting_for"]) if x).casefold()
            if all(w in text for w in words):
                found.append(i)
        if done:
            found.sort(key=lambda i: -(i["done_at"] or 0))
        elif not project:  # the steps of a project stay in their order
            found.sort(key=lambda i: i["due"] or "9999")
        return {"tasks": [t.json(i) for i in found[:MAX_TASKS]], "total": len(found)}

    @r.get("/projects")
    def projects(user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        t = Tasks(conn, user)
        found, out = t.projects(), []
        for p in found[:MAX_PROJECTS]:
            nxt = {k["id"] for k in t.next_steps(p)}
            out.append({
                "id": p["id"], "name": t.title(p), "goal": p["goal"], "area": t.areas.get(p["area"]), "state": p["state"],
                "waiting_for": p["waiting_for"], "due": p["due"], "focus": p["id"] in t.focus, "any_order": bool(p["parallel"]),
                "steps_open": len(t.steps(p)), "steps_done": len(t.steps(p, False)),
                "steps": [{"id": k["id"], "text": k["text"], "state": k["state"], "waiting_for": k["waiting_for"], "due": k["due"],
                           "next_action": k["id"] in nxt} for k in t.steps(p)[:MAX_STEPS]],
            })
        return {"projects": out, "total": len(found)}

    @r.get("/lists")
    def lists(user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        t = Tasks(conn, user)
        return {"lists": [{
            "id": li["id"], "name": li["name"], "kind": li["kind"],
            "role": "inbox" if li["id"] == t.inbox else "tasks" if li["id"] == t.tasks else None,
            "shared_with": names_of(conn, db.members_of(conn, li["id"]), user["id"]),
            "open": sum(1 for i in t.items.values() if i["list_id"] == li["id"] and not i["done"]),
        } for li in t.lists.values()]}

    @r.get("/inbox")
    def inbox(user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        return inbox_input(conn, user)

    @r.get("/events")
    def events(request: Request, to: str, q: str | None = None, user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        first = asked(parse_day, request.query_params.get("from"), "from")
        last = asked(parse_day, to, "to")
        if last < first:
            raise HTTPException(422, "to is before from")
        if (last - first).days > MAX_EVENT_DAYS:
            raise HTTPException(422, f"from and to can be at most {MAX_EVENT_DAYS} days apart")
        if q is not None and len(q) > 200:
            raise HTTPException(422, "q has more than 200 characters")
        cals = calendars_of(conn, user["id"])
        words = (q or "").casefold().split()
        found = [e for e in read_events(conn, cals, first, last)
                 if all(w in f"{e['title']} {e['location']} {e['notes']}".casefold() for w in words)]
        default = default_calendar(cals, user["id"])
        return {
            "from": first.isoformat(), "to": last.isoformat(), "timezone": repeat.tz().key,
            "events": found[:MAX_EVENTS], "total": len(found),
            "calendars": [{"id": c["id"], "name": c["name"], "can_change": can_change(c), "hidden": bool(c["my_hidden"]),
                           "default": default is not None and c["id"] == default["id"],
                           "shared_with": names_of(conn, cdb.members_of(conn, c["id"]), user["id"])} for c in cals.values()],
        }

    @r.post("/tasks")
    def add_task(body: TaskBody, user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        """Add a task to the user's Inbox."""

        def fields() -> dict:
            f: dict = {"text": clean_text(body.text, "text", sync.MAX_TEXT)}
            if not f["text"]:
                raise Bad("text must not be empty")
            if body.notes:
                f["notes"] = clean_text(body.notes, "notes", sync.MAX_NOTES)
            if body.due:
                f["due"] = parse_day(body.due, "due").isoformat()
            if body.remind_at:
                f["remind_at"] = parse_time(body.remind_at, "remind_at")
                if utc_time(f["remind_at"]) <= datetime.now(UTC):
                    raise Bad(f"the reminder time {say_time(f['remind_at'])} has passed")
            return f

        new, rid = asked(fields), str(uuid.uuid4())
        with db.tx(conn):
            inbox = db.inbox_of(conn, user["id"])
            if inbox is None or conn.execute("SELECT 1 FROM lists WHERE id = ? AND deleted = 0", (inbox,)).fetchone() is None:
                raise HTTPException(409, "you have no Inbox to add to")
            plan = Plan("", [("item", rid, {"list_id": inbox, **new})], rid)
            asked(carry_out, conn, user, plan)
        t = Tasks(conn, user)
        return t.json(t.items[rid])

    @r.post("/changes/check")
    def changes_check(body: CheckBody, user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        return asked(check_change, conn, user, body.kind, body.target_id, body.fields)

    @r.post("/changes")
    def changes(body: ChangeBody, user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        return asked(make_change, conn, user, body)

    @r.get("/suggest/wait")
    async def suggest_wait(request: Request, wait: int = 25, user=Depends(me)):
        """Held until Clarify asks for suggestions, at most `wait` seconds: `{wanted: bool}`."""
        uid, loop = user["id"], asyncio.get_running_loop()
        until = loop.time() + max(0, min(wait, SUGGEST_WAIT_MAX))
        while not await request.is_disconnected():  # a caller that left must not take the request with it
            if _take_suggest(uid):
                return {"wanted": True}
            left = until - loop.time()
            if left <= 0 or live.closing:
                break
            await asyncio.sleep(min(0.5, left))
        return {"wanted": False}

    @r.get("/suggest/input")
    def get_suggest_input(user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        return suggest_input(conn, user)

    @r.put("/items/{item_id}/suggestion")
    def put_suggestion(item_id: str, body: dict | None = Body(None), user=Depends(me), conn: sqlite3.Connection = Depends(get_conn)):
        """Set (object) or clear (null) the Clarify suggestion of an Inbox item; rules of PUT /api/items/{id}/suggestion."""
        if body is not None:
            try:
                body = sync.clean_suggestion(body)
            except ValueError as e:
                raise HTTPException(422, str(e)) from None
            body.setdefault("by", "agent")
            body["at"] = db.now_ms()
        with db.tx(conn):
            row = conn.execute("SELECT * FROM items WHERE id = ? AND deleted = 0", (item_id,)).fetchone()
            if row is None:
                raise HTTPException(404, "item not found")
            if not db.is_member(conn, row["list_id"], user["id"]):
                raise HTTPException(403, "not a member")
            if body is not None and (row["done"] or row["parent_id"] or not db.is_inbox(conn, row["list_id"])):
                raise HTTPException(409, "the item is not in the Inbox any more")
            sync.set_suggestion(conn, row, body, db.now_ms())
            return db.item_json(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())

    return r
