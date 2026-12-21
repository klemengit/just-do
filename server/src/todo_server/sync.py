"""Applying client changes (per-field last-write-wins) and pulling updates."""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from datetime import UTC, datetime
from typing import Annotated

from pydantic import Field

from . import db, repeat as repeat_mod

log = logging.getLogger("todo.sync")
MAX_TEXT, MAX_NOTES, MAX_LIST_NAME, MAX_WAITING_FOR = 10_000, 50_000, 200, 200
MAX_NAME, MAX_GOAL, MAX_AREA = 200, 2000, 40
NCOLORS = 8  # same as NCOLORS in web/todo/app.js
LIST_FIELDS = {"name", "kind", "color", "checklist", "position", "deleted", "pinned", "pin_pos"}
MEMBER_FIELDS = ("pinned", "pin_pos")  # stored per user in list_members, not on the list
ITEM_FIELDS = {
    "list_id", "text", "store", "tags", "notes", "done", "done_at", "due", "remind_at", "remind_email", "repeat", "position",
    "deleted", "state", "waiting_for", "state_date", "parent_id", "kind", "name", "goal", "parallel", "area", "context",
}
# Item fields whose names (or rules) differ from the list fields of the same name.
ITEM_ONLY = {"kind", "name", "goal", "parallel", "area", "context"}
ITEM_KINDS = ("task", "project", "reference")
STATES = ("normal", "waiting", "later")
# Suggestions: the Clarify choices ("What is it?") and states, and the longest value of each text field.
SUGGEST_KINDS = ("now", "task", "step", "newproject", "list", "reference", "trash")
SUGGEST_STATES = ("focus", "normal", "waiting", "later")
SUGGEST_TEXT = {"text": 2000, "who": 200, "area": MAX_AREA, "project_id": 64, "name": MAX_NAME, "goal": MAX_GOAL,
                "next": 2000, "list_id": 64, "why": 500, "by": 60}
# Called as text_hook(item_id, text) after an item is written with a text field. Set by the app.
text_hook = None
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


INT_MAX = 2**53  # largest whole number a client may send (JavaScript's safe range; SQLite holds 2**63)
NUM_MAX = 1e15  # largest decimal number (list positions)
SafeInt = Annotated[int, Field(ge=-INT_MAX, le=INT_MAX)]
SafeStrictInt = Annotated[int, Field(strict=True, ge=-INT_MAX, le=INT_MAX)]
SafeNum = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-NUM_MAX, le=NUM_MAX)]


def is_date(v) -> bool:
    """A real calendar date 'YYYY-MM-DD' (2026-02-30 and 2026-13-01 are not)."""
    if not (isinstance(v, str) and _DATE.match(v)):
        return False
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def is_utc_stamp(v) -> bool:
    """A real UTC time 'YYYY-MM-DDTHH:MM:SSZ' (T25:00:00Z is not)."""
    if not isinstance(v, str):
        return False
    try:
        datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and -INT_MAX <= v <= INT_MAX


def _is_num(v) -> bool:
    """A finite number: infinity, NaN and absurdly large values (position 1e999) are refused."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return -NUM_MAX <= v <= NUM_MAX
    return isinstance(v, float) and math.isfinite(v) and -NUM_MAX <= v <= NUM_MAX


def normalize_tags(v) -> list[str] | None:
    """Lowercase, strip a leading '#', drop empties and duplicates, cut to 30 chars. None if empty."""
    if v is None:
        return None
    if not isinstance(v, list) or not all(isinstance(t, str) for t in v):
        raise ValueError
    out: list[str] = []
    for t in v:
        t = t.strip().lstrip("#").strip().lower()[:30]
        if t and t not in out:
            out.append(t)
    return out or None


def _clean_field(name: str, v):
    """Return the storage value for a field or raise ValueError."""
    if name in ("deleted", "done", "checklist", "pinned", "remind_email"):
        if not isinstance(v, bool):
            raise ValueError
        return int(v)
    if name == "position":
        if not _is_num(v):
            raise ValueError
        return float(v)
    if name == "pin_pos":
        if v is not None and not _is_num(v):
            raise ValueError
        return None if v is None else float(v)
    if name == "color":
        if v is not None and not (_is_int(v) and 0 <= v < NCOLORS):
            raise ValueError
        return v
    if name == "done_at":
        if v is not None and not _is_int(v):
            raise ValueError
        return v
    if name == "state":
        if v not in STATES:
            raise ValueError
        return v
    if name == "waiting_for":
        if v is not None and not isinstance(v, str):
            raise ValueError
        return (v or "").strip()[:MAX_WAITING_FOR] or None
    if name in ("due", "state_date"):
        if v is not None and not is_date(v):
            raise ValueError
        return v
    if name == "remind_at":
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError
        dt = datetime.fromisoformat(v)  # ValueError if malformed
        if dt.tzinfo is None:
            raise ValueError
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if name == "repeat":
        if v is not None:
            repeat_mod.validate(v)
        return v
    if name == "store":
        if v is not None and not isinstance(v, str):
            raise ValueError
        parts, seen = [], set()
        for part in (v or "").split(","):  # several stores are joined with ", "
            part = part.strip()
            if part and part.casefold() not in seen:
                seen.add(part.casefold())
                parts.append(part)
        return ", ".join(parts) or None
    if name == "tags":
        tags = normalize_tags(v)
        return json.dumps(tags, ensure_ascii=False) if tags else None
    if name == "kind":
        if v not in ("tasks", "shopping"):
            raise ValueError
        return v
    if name in ("name", "text"):
        if not isinstance(v, str) or len(v) > (MAX_LIST_NAME if name == "name" else MAX_TEXT):
            raise ValueError
        return v.strip()
    if name == "parent_id":
        if v is not None and not (isinstance(v, str) and v):
            raise ValueError
        return v
    if name in ("notes", "list_id"):
        if not isinstance(v, str) or (name == "notes" and len(v) > MAX_NOTES):
            raise ValueError
        return v
    raise ValueError


def _clean_item_field(name: str, v):
    """Storage value of an item-only field (kind, name, goal, parallel, area) or raise ValueError."""
    if name == "kind":
        if v not in ITEM_KINDS:
            raise ValueError
        return v
    if name == "parallel":
        if not isinstance(v, bool):
            raise ValueError
        return int(v)
    limit = {"name": MAX_NAME, "goal": MAX_GOAL, "area": MAX_AREA, "context": MAX_AREA}[name]
    if v is not None and not (isinstance(v, str) and len(v) <= limit):
        raise ValueError
    return (v or "").strip() or None


def clean_suggestion(v) -> dict:
    """A suggestion for storage, or ValueError with the reason. `kind` is required; the text fields are
    trimmed (empty ones dropped) and capped (see SUGGEST_TEXT); `at` and unknown keys are dropped."""
    if not isinstance(v, dict):
        raise ValueError("suggestion must be an object or null")
    if v.get("kind") not in SUGGEST_KINDS:
        raise ValueError(f"kind must be one of {', '.join(SUGGEST_KINDS)}")
    out: dict = {"kind": v["kind"]}
    if v.get("state") is not None:
        if v["state"] not in SUGGEST_STATES:
            raise ValueError(f"state must be one of {', '.join(SUGGEST_STATES)}")
        out["state"] = v["state"]
    if v.get("first") is not None:
        if not isinstance(v["first"], bool):
            raise ValueError("first must be true or false")
        out["first"] = v["first"]
    for k, limit in SUGGEST_TEXT.items():
        x = v.get(k)
        if x is None:
            continue
        if not isinstance(x, str):
            raise ValueError(f"{k} must be a string")
        x = x.strip()
        if len(x) > limit:
            raise ValueError(f"{k} is longer than {limit} characters")
        if x:
            out[k] = x
    return out


def set_suggestion(conn: sqlite3.Connection, row: sqlite3.Row, value: dict | None, ts: int) -> None:
    """Store (or clear, value None) an item's suggestion: an ordinary write with a new rev, so it syncs."""
    if value is None and row["suggestion"] is None:
        return
    fts = db.field_ts_of(row)
    fts["suggestion"] = max(ts, fts.get("suggestion", 0) + 1)
    conn.execute(
        "UPDATE items SET suggestion = ?, field_ts = ?, rev = ? WHERE id = ?",
        (json.dumps(value, ensure_ascii=False) if value is not None else None, json.dumps(fts), db.bump_rev(conn), row["id"]),
    )


def _canon_stores(conn: sqlite3.Connection, joined: str, uid: int | None = None) -> str:
    """Use the store-set spelling of each store; add unknown stores to the set (max 30, names up to 40)."""
    current = db.get_store_set(conn, uid)
    names = list(current)
    by_fold = {n.casefold(): n for n in names}
    out = []
    for part in joined.split(", "):
        known = by_fold.get(part.casefold())
        if known is None and len(names) < 30 and len(part) <= 40:
            names.append(part)
            by_fold[part.casefold()] = known = part
        out.append(known or part)
    if names != current:
        db.set_store_set(conn, names, commit=False, uid=uid)  # caller holds the transaction
    return ", ".join(out)


def apply_change(conn: sqlite3.Connection, uid: int, ch, fetch_titles: bool = True) -> str | None:
    """Apply one change. Returns None on success or a rejection reason. `fetch_titles=False`: do not look up the
    page titles of links in the text (text_hook), for text the user did not type."""
    if not isinstance(ch, dict):
        return "malformed change"
    entity, rid, ts, fields = ch.get("entity"), ch.get("id"), ch.get("ts"), ch.get("fields")
    if entity not in ("item", "list", "focus") or not isinstance(rid, str) or not rid:
        return "malformed change"
    if not _is_int(ts) or not isinstance(fields, dict):
        return "malformed change"
    if entity == "focus":
        if not isinstance(fields.get("on"), bool):
            return "invalid value for on"
        set_focus(conn, uid, rid, ts, fields["on"])
        return None
    allowed = ITEM_FIELDS if entity == "item" else LIST_FIELDS
    clean = {}
    for k, v in fields.items():
        if k not in allowed:
            continue  # rev, created_by, members, unknown: ignored
        try:
            clean[k] = _clean_item_field(k, v) if entity == "item" and k in ITEM_ONLY else _clean_field(k, v)
        except (ValueError, OverflowError):
            return f"invalid value for {k}"
    if entity == "item":
        if clean.get("store"):
            clean["store"] = _canon_stores(conn, clean["store"], uid)
        err = _apply_item(conn, uid, rid, ts, clean)
        if err is None and fetch_titles and "text" in clean and text_hook is not None:
            row = conn.execute("SELECT text FROM items WHERE id = ?", (rid,)).fetchone()
            if row is not None:
                text_hook(rid, row["text"])
        return err
    if clean.get("deleted") and db.is_inbox(conn, rid):
        return "an inbox cannot be deleted"
    if clean.get("deleted") and db.is_tasks_list(conn, rid):
        return "the Tasks list cannot be deleted"
    return _apply_list(conn, uid, rid, ts, clean)


def _lww(conn, table: str, row: sqlite3.Row, ts: int, clean: dict) -> None:
    fts = db.field_ts_of(row)
    updates = {}
    changed = False
    for k, v in clean.items():
        if ts >= fts.get(k, -1):
            if row[k] != v or fts.get(k) != ts:
                changed = True
            fts[k] = ts
            updates[k] = v
    if not changed:
        return
    if table == "items" and row["suggestion"] is not None and (
        updates.get("list_id", row["list_id"]) != row["list_id"] or updates.get("done") or updates.get("deleted")
        or updates.get("parent_id")
    ):
        updates["suggestion"] = None  # clarified: the item left the Inbox, was ticked off, deleted or made a step
        fts["suggestion"] = ts
    if "deleted" in updates:
        updates["deleted_at"] = ts if updates["deleted"] else None
    if table == "items" and "remind_at" in updates and updates["remind_at"] != row["remind_at"]:
        updates["reminded_at"] = None  # a new reminder time re-arms the push
    cols = ", ".join(f"{k} = ?" for k in updates)
    rev = db.bump_rev(conn)
    conn.execute(
        f"UPDATE {table} SET {cols}, field_ts = ?, rev = ? WHERE id = ?",
        (*updates.values(), json.dumps(fts), rev, row["id"]),
    )
    if table == "items":
        now = {**dict(row), **updates}
        if now["done"] or now["deleted"] or now["state"] != "normal":
            clear_focus(conn, row["id"])  # a done, deleted, Waiting or Later task is never in anyone's Focus
    if table == "items" and updates.get("list_id", row["list_id"]) != row["list_id"]:
        # Remember where the item came from, so members of the old list can be told it left.
        conn.execute(
            "INSERT INTO item_moves (item_id, from_list, rev) VALUES (?,?,?)", (row["id"], row["list_id"], rev)
        )
    if table == "items":
        _cascade(conn, row, ts, updates)


def _cascade(conn: sqlite3.Connection, row: sqlite3.Row, ts: int, updates: dict) -> None:
    """A project and its subtasks move, are deleted and come back together, in the same transaction."""
    if "list_id" in updates and updates["list_id"] != row["list_id"]:
        for kid in conn.execute("SELECT * FROM items WHERE parent_id = ? AND list_id != ?", (row["id"], updates["list_id"])).fetchall():
            kts = max(ts, db.field_ts_of(kid).get("list_id", -1))  # the subtask must follow, whatever its own stamp
            _lww(conn, "items", kid, kts, {"list_id": updates["list_id"]})
    if "deleted" in updates and updates["deleted"] != row["deleted"]:
        if updates["deleted"]:
            kids = conn.execute("SELECT * FROM items WHERE parent_id = ? AND deleted = 0", (row["id"],)).fetchall()
        elif row["deleted_at"] is not None:  # undo: only the subtasks that went with the project
            kids = conn.execute(
                "SELECT * FROM items WHERE parent_id = ? AND deleted = 1 AND deleted_at = ?", (row["id"], row["deleted_at"])
            ).fetchall()
        else:
            kids = []
        for kid in kids:
            _lww(conn, "items", kid, ts, {"deleted": updates["deleted"]})


def _parent_ok(conn: sqlite3.Connection, rid: str, list_id: str, parent_id: str | None, live_only: bool = True) -> bool:
    """A parent must be another item of the same list that has no parent itself and is not a reference,
    and the item must have no subtasks."""
    if parent_id is None:
        return True
    if parent_id == rid:
        return False
    p = conn.execute("SELECT list_id, parent_id, deleted, kind FROM items WHERE id = ?", (parent_id,)).fetchone()
    if p is None or p["list_id"] != list_id or p["parent_id"] is not None or (live_only and p["deleted"]):
        return False
    if p["kind"] == "reference":
        return False
    return conn.execute("SELECT 1 FROM items WHERE parent_id = ? AND deleted = 0 LIMIT 1", (rid,)).fetchone() is None


def _fix_parent(conn: sqlite3.Connection, rid: str, ts: int) -> None:
    """After a merge: a subtask whose parent is gone, in another list or itself a subtask becomes top-level."""
    row = conn.execute("SELECT * FROM items WHERE id = ?", (rid,)).fetchone()
    if row is None or row["parent_id"] is None or _parent_ok(conn, rid, row["list_id"], row["parent_id"], live_only=False):
        return
    fts = db.field_ts_of(row)
    fts["parent_id"] = max(ts, fts.get("parent_id", 0))
    conn.execute("UPDATE items SET parent_id = NULL, field_ts = ?, rev = ? WHERE id = ?", (json.dumps(fts), db.bump_rev(conn), rid))


def _promote_parent(conn: sqlite3.Connection, rid: str, ts: int) -> None:
    """A task that gains a subtask becomes a project, named after its text when it has no name.

    Only in an own-work list (some user's Inbox or private Tasks list). In any other list (shopping, a
    checklist, a shared list) the subtasks stay plain subtasks of a plain task.
    """
    row = conn.execute("SELECT parent_id FROM items WHERE id = ?", (rid,)).fetchone()
    if row is None or row["parent_id"] is None:
        return
    p = conn.execute("SELECT * FROM items WHERE id = ?", (row["parent_id"],)).fetchone()
    if p is None or p["kind"] != "task" or p["deleted"]:
        return
    if not (db.is_inbox(conn, p["list_id"]) or db.is_tasks_list(conn, p["list_id"])):
        return
    fields = {"kind": "project"}
    if not p["name"]:
        fields["name"] = p["text"][:MAX_NAME]
    fts = db.field_ts_of(p)
    _lww(conn, "items", p, max([ts] + [fts.get(k, -1) for k in fields]), fields)


def _apply_member_fields(conn, uid: int, rid: str, ts: int, clean: dict) -> None:
    """Per-user pin fields: LWW per field on the caller's list_members row only.

    The list rev is bumped so the caller's other devices pull the list again. Other
    members re-pull an identical record (their own pinned and pin_pos are unchanged).
    """
    m = db.member_row(conn, rid, uid)
    fts = json.loads(m["pin_ts"])
    updates = {}
    changed = False
    for k in MEMBER_FIELDS:
        if k in clean and ts >= fts.get(k, -1):
            changed |= m[k] != clean[k] or fts.get(k) != ts
            updates[k] = clean[k]
            fts[k] = ts
    if not changed:
        return
    cols = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE list_members SET {cols}, pin_ts = ? WHERE list_id = ? AND user_id = ?",
        (*updates.values(), json.dumps(fts), rid, uid),
    )
    conn.execute("UPDATE lists SET rev = ? WHERE id = ?", (db.bump_rev(conn), rid))


def _apply_list(conn, uid, rid, ts, clean) -> str | None:
    member = {k: clean.pop(k) for k in MEMBER_FIELDS if k in clean}
    err = _apply_list_shared(conn, uid, rid, ts, clean)
    if err is None and member:
        _apply_member_fields(conn, uid, rid, ts, member)
    return err


def _apply_list_shared(conn, uid, rid, ts, clean) -> str | None:
    row = conn.execute("SELECT * FROM lists WHERE id = ?", (rid,)).fetchone()
    if row is None:
        if not clean.get("name"):
            return "name required"
        conn.execute(
            "INSERT INTO lists (id, name, kind, color, checklist, position, deleted, deleted_at, rev, field_ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                rid,
                clean["name"],
                clean.get("kind", "tasks"),
                clean.get("color"),
                clean.get("checklist", 0),
                clean.get("position", float(ts)),
                clean.get("deleted", 0),
                ts if clean.get("deleted") else None,
                db.bump_rev(conn),
                json.dumps({k: ts for k in clean}),
            ),
        )
        db.add_list_member(conn, rid, uid, pinned=True)
        return None
    if not db.is_member(conn, rid, uid):
        return "not a member"
    if "name" in clean and not clean["name"]:
        return "invalid value for name"
    _lww(conn, "lists", row, ts, clean)
    return None


def _apply_item(conn, uid, rid, ts, clean) -> str | None:
    row = conn.execute("SELECT * FROM items WHERE id = ?", (rid,)).fetchone()
    if row is None:
        if "list_id" not in clean or not clean.get("text"):
            return "list_id and text required"
        if not db.is_member(conn, clean["list_id"], uid):
            return "not a member"
        if not _parent_ok(conn, rid, clean["list_id"], clean.get("parent_id")):
            clean.pop("parent_id", None)  # an invalid parent: the item is created at the top level
        conn.execute(
            """INSERT INTO items (id, list_id, text, store, tags, notes, done, done_at, due, remind_at, remind_email, repeat,
                                  position, deleted, deleted_at, created_by, created_at, rev, field_ts,
                                  state, waiting_for, state_date, parent_id, kind, name, goal, parallel, area, context)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rid,
                clean["list_id"],
                clean["text"],
                clean.get("store"),
                clean.get("tags"),
                clean.get("notes", ""),
                clean.get("done", 0),
                clean.get("done_at"),
                clean.get("due"),
                clean.get("remind_at"),
                clean.get("remind_email", 0),
                clean.get("repeat"),
                clean.get("position", float(ts)),
                clean.get("deleted", 0),
                ts if clean.get("deleted") else None,
                uid,
                ts,
                db.bump_rev(conn),
                json.dumps({k: ts for k in clean}),
                clean.get("state", "normal"),
                clean.get("waiting_for"),
                clean.get("state_date"),
                clean.get("parent_id"),
                clean.get("kind", "task"),
                clean.get("name"),
                clean.get("goal"),
                clean.get("parallel", 0),
                clean.get("area"),
                clean.get("context"),
            ),
        )
        if clean.get("parent_id"):
            _promote_parent(conn, rid, ts)
        return None
    if not db.is_member(conn, row["list_id"], uid):
        return "not a member"
    if "list_id" in clean and clean["list_id"] != row["list_id"]:
        if not db.is_member(conn, clean["list_id"], uid):
            return "not a member"
    if "text" in clean and not clean["text"]:
        return "invalid value for text"
    new_list = clean.get("list_id", row["list_id"])
    if new_list != row["list_id"] and row["parent_id"] and "parent_id" not in clean:
        clean["parent_id"] = None  # a subtask moved on its own becomes a task of the new list
    rejected_parent = False
    if clean.get("parent_id") is not None and not _parent_ok(conn, rid, new_list, clean["parent_id"]):
        del clean["parent_id"]  # not a valid parent: ignored, the item keeps its place
        rejected_parent = True
    _lww(conn, "items", row, ts, clean)
    if rejected_parent:
        conn.execute("UPDATE items SET rev = ? WHERE id = ?", (db.bump_rev(conn), rid))  # tell the client what is true
    _fix_parent(conn, rid, ts)
    if clean.get("parent_id"):
        _promote_parent(conn, rid, ts)
    return None


def clear_focus(conn: sqlite3.Connection, item_id: str) -> None:
    """Take an item out of every user's Focus (rows stay, inactive, so the change syncs)."""
    for r in conn.execute("SELECT user_id FROM item_focus WHERE item_id = ? AND active = 1", (item_id,)).fetchall():
        conn.execute(
            "UPDATE item_focus SET active = 0, rev = ? WHERE user_id = ? AND item_id = ?",
            (db.bump_rev(conn), r["user_id"], item_id),
        )


def set_focus(conn: sqlite3.Connection, uid: int, item_id: str, ts: int, on: bool) -> None:
    """Per-user Focus flag, last write wins on ts. Never rejects: an unknown item or one the user
    cannot see is ignored, and a done, deleted, Waiting or Later item cannot be put in Focus."""
    item = conn.execute("SELECT list_id, done, deleted, state FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None or not db.is_member(conn, item["list_id"], uid):
        return
    refused = on and bool(item["done"] or item["deleted"] or item["state"] != "normal")
    if refused:
        on = False
    cur = conn.execute("SELECT * FROM item_focus WHERE user_id = ? AND item_id = ?", (uid, item_id)).fetchone()
    if cur is None:
        if on or refused:  # a refused request leaves an inactive row, so the asking device hears "off"
            conn.execute(
                "INSERT INTO item_focus (user_id, item_id, active, ts, rev) VALUES (?,?,?,?,?)",
                (uid, item_id, int(on), ts, db.bump_rev(conn)),
            )
        return
    if ts < cur["ts"] or bool(cur["active"]) == on:
        return
    conn.execute(
        "UPDATE item_focus SET active = ?, ts = ?, rev = ? WHERE user_id = ? AND item_id = ?",
        (int(on), ts, db.bump_rev(conn), uid, item_id),
    )


def focus_items(conn: sqlite3.Connection, uid: int) -> list[sqlite3.Row]:
    """The user's Focus tasks: active rows of open, Normal items in lists they are a member of."""
    return conn.execute(
        """SELECT i.* FROM item_focus f JOIN items i ON i.id = f.item_id
           JOIN list_members m ON m.list_id = i.list_id AND m.user_id = f.user_id
           WHERE f.user_id = ? AND f.active = 1 AND i.done = 0 AND i.deleted = 0 AND i.state = 'normal'
           ORDER BY f.ts, i.id""",
        (uid,),
    ).fetchall()


def wake_later(conn: sqlite3.Connection, today: str, now: int | None = None) -> int:
    """Later items whose date has come become Normal again, as an ordinary write (new rev and field_ts).

    The return date goes to `due` when the task has none, so the task shows in Today and stays
    visible as overdue until it is done. Returns the number of items changed.
    """
    now = now or db.now_ms()
    rows = conn.execute(
        "SELECT * FROM items WHERE state = 'later' AND state_date IS NOT NULL AND state_date <= ? AND deleted = 0",
        (today,),
    ).fetchall()
    n = 0
    for row in rows:
        try:
            fts = db.field_ts_of(row)
            ts = max(now, max(fts.get(k, 0) for k in ("state", "state_date", "due")) + 1)
            fields = {"state": "normal", "state_date": None}
            if not row["due"]:
                fields["due"] = row["state_date"]
            _lww(conn, "items", row, ts, fields)
            conn.execute("UPDATE items SET woke_at = ? WHERE id = ?", (ts, row["id"]))
            n += 1
        except Exception:  # noqa: BLE001 - one bad row must not stop the others
            log.warning("could not wake item %s", row["id"], exc_info=True)
    return n


def pull(conn: sqlite3.Connection, uid: int, since: int) -> dict:
    list_rows = conn.execute(
        """SELECT l.* FROM lists l JOIN list_members m ON m.list_id = l.id
           WHERE m.user_id = ? AND l.rev > ? ORDER BY l.rev""",
        (uid, since),
    ).fetchall()
    item_rows = conn.execute(
        """SELECT i.* FROM items i JOIN list_members m ON m.list_id = i.list_id
           WHERE m.user_id = ? AND i.rev > ? ORDER BY i.rev""",
        (uid, since),
    ).fetchall()
    list_ids = [
        r[0] for r in conn.execute("SELECT list_id FROM list_members WHERE user_id = ?", (uid,))
    ]
    removed = [
        r[0]
        for r in conn.execute(
            """SELECT DISTINCT mv.item_id FROM item_moves mv
               JOIN list_members fm ON fm.list_id = mv.from_list AND fm.user_id = ?
               JOIN items i ON i.id = mv.item_id
               WHERE mv.rev > ?
                 AND NOT EXISTS (SELECT 1 FROM list_members cm WHERE cm.list_id = i.list_id AND cm.user_id = ?)""",
            (uid, since, uid),
        )
    ]
    focus = [
        {"id": r["item_id"], "on": bool(r["active"]), "rev": r["rev"]}
        for r in conn.execute("SELECT * FROM item_focus WHERE user_id = ? AND rev > ? ORDER BY rev", (uid, since))
    ]
    me = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return {
        "focus": focus,
        "focus_limit": me["focus_limit"] if me else 5,
        "screens": db.screens_json(me) if me else None,
        "review": {k: v for k, v in db.review_json(me).items()} if me else None,
        "removed_items": removed,
        "lists": [db.list_json_for(conn, r, uid) for r in list_rows],
        "items": [db.item_json(r) for r in item_rows],
        "list_ids": list_ids,
        "inbox_id": db.inbox_of(conn, uid),
        "tasks_id": me["tasks_id"] if me else None,
        "lists_wizard_at": me["lists_wizard_at"] if me else None,
        "areas": db.areas_of(me) if me else None,
        "contexts": db.contexts_of(me) if me else None,
    }
