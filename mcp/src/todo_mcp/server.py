"""MCP server for the household todo app (stdio). Config: TODO_URL, TODO_USER, TODO_PASSWORD."""

from __future__ import annotations

import os
import sys
import time
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("todo")


class TodoError(Exception):
    """Shown to the agent as the tool error message."""


class Api:
    """Small HTTP client: logs in on first use, keeps the token in memory, re-logs on 401."""

    def __init__(self) -> None:
        self.token: str | None = None
        self.http: httpx.Client | None = None

    def _client(self) -> httpx.Client:
        if self.http is None:
            url = os.environ.get("TODO_URL")
            if not url:
                raise TodoError("TODO_URL is not set")
            self.http = httpx.Client(base_url=url.rstrip("/"), timeout=20)
        return self.http

    def _login(self) -> None:
        user, pw = os.environ.get("TODO_USER"), os.environ.get("TODO_PASSWORD")
        if not user or not pw:
            raise TodoError("TODO_USER and TODO_PASSWORD must be set")
        r = self._client().post("/api/login", json={"username": user, "password": pw, "device": "mcp"})
        if r.status_code != 200:
            raise TodoError(f"login failed: {_detail(r)}")
        self.token = r.json()["token"]

    def call(self, method: str, path: str, **kw):
        if self.token is None:
            self._login()
        for attempt in (1, 2):
            try:
                r = self._client().request(method, path, headers={"Authorization": f"Bearer {self.token}"}, **kw)
            except httpx.HTTPError as e:
                raise TodoError(f"cannot reach the todo server: {e}") from e
            if r.status_code == 401 and attempt == 1:
                self._login()
                continue
            break
        if r.status_code >= 400:
            raise TodoError(f"{r.status_code}: {_detail(r)}")
        return r.json()


def _detail(r: httpx.Response) -> str:
    try:
        return str(r.json().get("detail", r.text))
    except Exception:
        return r.text


api = Api()


# --- helpers ------------------------------------------------------------------


def _users() -> list[dict]:
    return api.call("GET", "/api/users")


def _name_of(user_id: int, users: list[dict]) -> str:
    return next((u["username"] for u in users if u["id"] == user_id), str(user_id))


def _list_id(ref: str) -> str:
    """Resolve a list name (case-insensitive) or id to an id."""
    lists = api.call("GET", "/api/lists")
    for l in lists:
        if l["id"] == ref:
            return l["id"]
    hits = [l for l in lists if l["name"].casefold() == ref.strip().casefold()]
    if len(hits) == 1:
        return hits[0]["id"]
    if hits:
        raise TodoError(f"several lists are named '{ref}'; use the id")
    names = ", ".join(l["name"] for l in lists)
    raise TodoError(f"no list '{ref}'. Your lists: {names}")


def _item(i: dict) -> dict:
    return {
        "id": i["id"], "list_id": i["list_id"], "text": i["text"], "store": i["store"],
        "done": i["done"], "due": i["due"], "remind": i["remind_at"], "remind_email": i.get("remind_email", False), "notes": i["notes"],
        "tags": i.get("tags"), "repeat": i.get("repeat"),
        "state": i.get("state", "normal"), "waiting_for": i.get("waiting_for"), "state_date": i.get("state_date"),
        "focus": i.get("focus", False), "parent_id": i.get("parent_id"),
        "kind": i.get("kind", "task"), "name": i.get("name"), "goal": i.get("goal"), "parallel": i.get("parallel", False),
        "area": i.get("area"), "context": i.get("context"), "suggestion": i.get("suggestion"),
        **({"subtasks_open": i["subtasks_open"], "subtasks_total": i["subtasks_total"]} if "subtasks_total" in i else {}),
    }


def _zone() -> ZoneInfo:
    """TODO_TZ, else the machine's zone (TZ, /etc/localtime), else UTC."""
    name = os.environ.get("TODO_TZ") or os.environ.get("TZ", "").lstrip(":")
    if not name and "zoneinfo/" in os.path.realpath("/etc/localtime"):
        name = os.path.realpath("/etc/localtime").split("zoneinfo/", 1)[1]
    try:
        return ZoneInfo(name or "UTC")
    except (KeyError, ValueError, OSError):
        return ZoneInfo("UTC")


def to_utc(value: str) -> str:
    """'2026-11-18T14:00' (local time, zone TODO_TZ, default the machine's zone) or a value with
    an offset/Z -> 'YYYY-MM-DDTHH:MM:SSZ' in UTC."""
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise TodoError(f"bad remind_at '{value}'; use YYYY-MM-DDTHH:MM (local time)") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_zone())
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_quick_add(text: str, known_stores: list[str]) -> tuple[str, str | None]:
    """'milk 2l @hofer @lidl' -> ('milk 2l', 'Hofer, Lidl'). Same rules as the PWA."""
    toks = text.split()
    n = len(toks)
    while n > 0 and len(toks[n - 1]) > 1 and toks[n - 1].startswith("@"):
        n -= 1
    if n == len(toks):
        return text.strip(), None
    if n == 0:
        return "", None  # only stores: ignored
    known = {s.casefold(): s for s in known_stores}
    out: list[str] = []
    for t in toks[n:]:
        store = t[1:].replace(",", "")
        name = known.get(store.casefold(), store[:1].upper() + store[1:])
        if name and name.casefold() not in {o.casefold() for o in out}:
            out.append(name)
    return " ".join(toks[:n]), ", ".join(out) or None


# --- tools --------------------------------------------------------------------


@mcp.tool()
def lists() -> list[dict]:
    """List the todo and shopping lists you can access: id, name, kind ("tasks" or "shopping"), checklist (bool) and member usernames."""
    users = _users()
    return [
        {"id": l["id"], "name": l["name"], "kind": l["kind"], "checklist": l["checklist"], "members": [_name_of(m, users) for m in l["members"]]}
        for l in api.call("GET", "/api/lists")
    ]


@mcp.tool()
def items(list: str, done: str = "open", state: str = "all", context: str | None = None) -> list[dict]:
    """Items of one list. `list` is a list name (any case) or id. `done` is "open" (default), "done" or "all".
    `state` is "all" (default), "normal", "waiting" or "later". Each item has state, waiting_for, state_date
    and `focus` (true when it is in your own Focus). A subtask has `parent_id`; a task with subtasks (a project)
    has `subtasks_open` and `subtasks_total`. `kind` is "task", "project" or "reference"; a project also has
    `name`, `goal` and `parallel` (true = its steps go in any order); `area` is an area key or null; `context` is a context (place) key or null. Pass `context` to list only the
    items with that context key ("" = items with no context)."""
    flag = {"open": "false", "done": "true", "all": "all"}.get(done)
    if flag is None:
        raise TodoError('done must be "open", "done" or "all"')
    params = {"done": flag, "state": state}
    if context is not None:
        params["context"] = context
    return [_item(i) for i in api.call("GET", f"/api/lists/{_list_id(list)}/items", params=params)]


@mcp.tool()
def add(
    list: str,
    text: str | list[str],
    tags: list[str] | None = None,
    repeat: str | None = None,
    due: str | None = None,
    remind_at: str | None = None,
    remind_email: bool | None = None,
    notes: str | None = None,
    state: str | None = None,
    waiting_for: str | None = None,
    state_date: str | None = None,
    parent: str | None = None,
    kind: str | None = None,
    name: str | None = None,
    goal: str | None = None,
    parallel: bool | None = None,
    area: str | None = None,
    context: str | None = None,
) -> list[dict]:
    """Add one or more items to a list. `text` is a string or a list of strings, one item each.
    Quick-add syntax: trailing `@store` tokens set the stores, e.g. "milk 2l @hofer" or "carrots @lidl @hofer" (stored as "Lidl, Hofer").
    `tags` (optional list, e.g. ["mealprep"]) is put on every created item.
    `repeat` (optional) makes the items repeat, format `<unit>:<n>[:<extra>]`, n 1..365:
    `d:N` every N days; `w:N` every N weeks; `w:N:mo,th` on those weekdays (mo tu we th fr sa su);
    `m:N` every N months; `m:N:DD` on day DD (clamped to month end); `y:N` every N years.
    Ticking a repeating item keeps it open and moves its due date to the next occurrence.
    `due` (optional) is a date, YYYY-MM-DD. `remind_at` (optional) is local time, YYYY-MM-DDTHH:MM
    with no offset (e.g. "2026-11-18T14:00"); a value with an offset or Z is also accepted.
    `remind_email` true also emails the reminder to list members who set an address (needs `remind_at`).
    `notes` (optional) is free text. `due`, `remind_at` and `notes` are put on every created item.
    `state` ("normal", "waiting", "later"), `waiting_for` and `state_date` (YYYY-MM-DD) set the task state, see `update`.
    `parent` (optional, an item id) makes the new items subtasks of that task. The parent must be in the same
    list and must not be a subtask itself (one level only). A task that gets its first subtask becomes a project.
    `kind`, `name`, `goal`, `parallel`, `area` and `context` are as in `update`.
    Returns the created items."""
    lid = _list_id(list)
    remind = to_utc(remind_at) if remind_at else None
    lines = [text] if isinstance(text, str) else text
    stores = list_stores()
    out = []
    for line in lines:
        name, store = parse_quick_add(line, stores)
        if not name:
            continue
        body = {"id": str(uuid.uuid4()), "list_id": lid, "text": name, "ts": int(time.time() * 1000)}
        if store:
            body["store"] = store
        if tags:
            body["tags"] = tags
        if repeat:
            body["repeat"] = repeat
        if due:
            body["due"] = due
        if remind:
            body["remind_at"] = remind
        if remind_email is not None:
            body["remind_email"] = remind_email
        if notes:
            body["notes"] = notes
        if state:
            body["state"] = state
        if waiting_for:
            body["waiting_for"] = waiting_for
        if state_date:
            body["state_date"] = state_date
        if parent:
            body["parent_id"] = parent
        for k, v in (("kind", kind), ("name", name), ("goal", goal), ("parallel", parallel), ("area", area), ("context", context)):
            if v is not None:
                body[k] = v
        out.append(_item(api.call("POST", "/api/items", json=body)))
    return out


def list_stores() -> list[str]:
    """Known store names: the household store set first, then ones used in items."""
    return api.call("GET", "/api/store-set") + api.call("GET", "/api/stores")


@mcp.tool()
def update(
    item_id: str,
    text: str | None = None,
    store: str | None = None,
    done: bool | None = None,
    due: str | None = None,
    notes: str | None = None,
    tags: list[str] | None = None,
    move_to_list: str | None = None,
    repeat: str | None = None,
    remind_at: str | None = None,
    remind_email: bool | None = None,
    state: str | None = None,
    waiting_for: str | None = None,
    state_date: str | None = None,
    focus: bool | None = None,
    parent: str | None = None,
    kind: str | None = None,
    name: str | None = None,
    goal: str | None = None,
    parallel: bool | None = None,
    area: str | None = None,
    context: str | None = None,
) -> dict:
    """Change an item. Only the given fields change. `due` is YYYY-MM-DD; "" clears due or store.
    `tags` replaces the item's tags (a list of words, no #); [] clears them.
    `done` true/false ticks or unticks; on a repeating item, done=true keeps it open and moves due
    (and reminder) to the next occurrence. `repeat` sets the rule, "" clears it; format
    `d:N`, `w:N`, `w:N:mo,th`, `m:N`, `m:N:DD`, `y:N` (N = 1..365; weekdays mo tu we th fr sa su).
    `remind_at` sets the reminder: local time YYYY-MM-DDTHH:MM with no offset (or a value with an
    offset/Z); "" clears it. `remind_email` true/false sets whether the reminder is also emailed.
    `state` is "normal", "waiting" or "later" (shared). `waiting_for` is who you wait for ("" clears).
    `state_date` (YYYY-MM-DD, "" clears) is the follow-up date for waiting, or the return date for later
    (a later item with a date becomes normal that day; without a date it is "someday").
    `focus` true/false puts the item in or out of your own Focus (not shared; waiting, later and done items cannot be in it).
    `parent` is the id of the task to make this item a subtask of ("" makes it a top-level task again); the parent
    must be in the same list and not a subtask itself, and a task that has subtasks cannot become one.
    Moving a task with `move_to_list` moves its subtasks too; a subtask moved on its own becomes a top-level task.
    Deleting a task deletes its subtasks. `move_to_list` is a list name or id.
    `kind` is "task", "project" or "reference". A project has a short `name`, a `goal` (what "done" looks like)
    and `parallel` (true = Any order: every open normal step is a next action; false = In order: only the first).
    `area` is an area key such as "work". `context` is a context (place) key such as "office"; a step has its own,
    it does not follow its project. "" clears name, goal, area or context. Returns the item."""
    body: dict = {}
    if text is not None:
        body["text"] = text
    if store is not None:
        body["store"] = store or None
    if done is not None:
        body["done"] = done
    if due is not None:
        body["due"] = due or None
    if notes is not None:
        body["notes"] = notes
    if tags is not None:
        body["tags"] = tags
    if repeat is not None:
        body["repeat"] = repeat or None
    if remind_at is not None:
        body["remind"] = to_utc(remind_at) if remind_at else None
    if remind_email is not None:
        body["remind_email"] = remind_email
    if state is not None:
        body["state"] = state
    if waiting_for is not None:
        body["waiting_for"] = waiting_for or None
    if state_date is not None:
        body["state_date"] = state_date or None
    if focus is not None:
        body["focus"] = focus
    if move_to_list is not None:
        body["list_id"] = _list_id(move_to_list)
    if parent is not None:
        body["parent_id"] = parent or None
    if kind is not None:
        body["kind"] = kind
    for k, v in (("name", name), ("goal", goal), ("area", area), ("context", context)):
        if v is not None:
            body[k] = v or None
    if parallel is not None:
        body["parallel"] = parallel
    if not body:
        raise TodoError("nothing to update")
    got = api.call("PATCH", f"/api/items/{item_id}", json=body)
    if "focus" not in got:
        got["focus"] = next((i["focus"] for i in api.call("GET", f"/api/lists/{got['list_id']}/items") if i["id"] == item_id), False)
    return _item(got)


@mcp.tool()
def suggest(
    item_id: str,
    kind: str | None = None,
    text: str | None = None,
    state: str | None = None,
    who: str | None = None,
    area: str | None = None,
    project_id: str | None = None,
    first: bool | None = None,
    name: str | None = None,
    goal: str | None = None,
    next: str | None = None,
    list_id: str | None = None,
    why: str | None = None,
) -> dict:
    """Suggest how to clarify an Inbox item; the app preselects it in Clarify, marked "suggested", and the
    user confirms or changes it. Without `kind` the item's suggestion is cleared.
    `kind` is "now" (under 2 minutes), "task", "step" (part of the project `project_id`; `first` true makes it
    the project's next action), "newproject" (`name`, `goal` = what "done" looks like, `next` = its first next
    action), "list" (put in the list `list_id`), "reference" or "trash". `text` is the task or step text,
    `state` is "focus", "normal", "waiting" (`who`: for whom) or "later" (someday), `area` an area key such as
    "work", `why` one short reason. Only items still in the Inbox take a suggestion. Returns the item."""
    if kind is None:
        body = None
    else:
        body = {"kind": kind, "by": "mcp"}
        for k, v in (("text", text), ("state", state), ("who", who), ("area", area), ("project_id", project_id),
                     ("first", first), ("name", name), ("goal", goal), ("next", next), ("list_id", list_id), ("why", why)):
            if v is not None:
                body[k] = v
    got = api.call("PUT", f"/api/items/{item_id}/suggestion", json=body)
    return _item(got)


@mcp.tool()
def delete(item_id: str) -> str:
    """Delete an item by id (it disappears on all devices)."""
    api.call("DELETE", f"/api/items/{item_id}")
    return "deleted"


@mcp.tool()
def create_list(name: str, kind: str = "tasks", checklist: bool = False) -> dict:
    """Create a new list that only you can see. `kind` is "tasks" or "shopping".
    `checklist` true makes it reusable: done items stay, and the app's Reset unticks them all.
    Share it afterwards with `share`."""
    l = api.call("POST", "/api/lists", json={"name": name, "kind": kind, "checklist": checklist})
    return {"id": l["id"], "name": l["name"], "kind": l["kind"], "checklist": l["checklist"]}


@mcp.tool()
def share(list: str, username: str) -> dict:
    """Give another user access to a list (name or id). Use `users` to see usernames."""
    l = api.call("POST", f"/api/lists/{_list_id(list)}/members", json={"username": username})
    return _members(l)


@mcp.tool()
def unshare(list: str, username: str) -> dict:
    """Remove a user's access to a list (name or id). The last member cannot be removed."""
    users = _users()
    target = next((u for u in users if u["username"].casefold() == username.strip().casefold()), None)
    if target is None:
        raise TodoError(f"no user '{username}'")
    l = api.call("DELETE", f"/api/lists/{_list_id(list)}/members/{target['id']}")
    return _members(l, users)


def _members(l: dict, users: list[dict] | None = None) -> dict:
    users = users or _users()
    return {"list": l["name"], "members": [_name_of(m, users) for m in l["members"]]}


@mcp.tool()
def users() -> list[str]:
    """Usernames you can share lists with."""
    return [u["username"] for u in _users()]


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
