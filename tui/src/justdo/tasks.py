"""`jd`: a small, fast terminal view of the todo tasks: Inbox, Today, Next, Projects and Lists.

Standard library only, so it starts at once. It shows the last downloaded data first and refreshes in the
background. Today, Next and Projects can be
filtered by area (Work, Personal ...). Enter shows a task's details, with a wrapping editor for its text and notes.
Ticking, adding, editing and moving a task go straight to the server; dates, repeats and #tags typed in the text are
read as in the web app (^d in the editor keeps a phrase as text). `jd --notify` shows reminders as desktop
notifications (notify.py). Settings and token are shared with `just-do` (~/.config/just-do/); `jd login` signs in.

Import only what the first frame needs; anything else is imported in the function that uses it (see test_startup).
"""

from __future__ import annotations

import curses
import json
import locale
import os
import re
import sys
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

from . import store

VIEWS = [("inbox", "Inbox", "i"), ("today", "Today", "t"), ("next", "Next", "n"), ("projects", "Projects", "p"),
         ("lists", "Lists", "l")]
DEFAULT_AREAS = [{"key": "work", "name": "Work"}, {"key": "personal", "name": "Personal"}]
ICON = "\U000f0752"
# the colours of the just-os `jos` apps (Tokyo Night, and Tokyo Night Day in the light theme)
MESSAGE_SECONDS = 2.0  # how long a result stays on the bottom line; errors stay until the next key
BUSY = ("Loading…", "Refreshing…")  # these stay until the download ends
PALETTES = {
    "dark": {"fg": "c0caf5", "muted": "565f89", "dim": "3b4261", "sel": "292e42", "blue": "7aa2f7",
             "green": "9ece6a", "yellow": "e0af68", "red": "f7768e", "magenta": "bb9af7"},
    "light": {"fg": "3760bf", "muted": "68709a", "dim": "8990b3", "sel": "c4c8da", "blue": "2e7de9",
              "green": "587539", "yellow": "8c6c3e", "red": "c64343", "magenta": "9854f1"},
}
LOOK: dict[tuple[str, bool], int] = {}  # (colour name, on the selected row) -> attribute; filled by setup_colours
KEYS = [("j k  ↓ ↑", "move"), ("gg  G", "first, last"), ("h l  ← →  Tab", "previous, next screen"),
        ("g+letter  1-9", "go to a screen"), ("o", "open the task's project"),
        ("⏎", "open a project or list, or a task's details"), ("esc  h", "back (in details); esc quits a list"), ("x  Space", "done"), ("a", "add; area (in details)"), ("e", "edit text"), ("d", "due date"), ("m", "move"),
        ("s", "store in a shopping list (space in the picker: add or remove)"),
        ("n", "notes (in details)"), ("A", "area"), ("c+letter", "context in Next (ca: all)"), ("r", "refresh"), ("?", "this list"), ("q", "quit")]


class Err(str):
    """A message for the bottom line that is shown in red."""


def theme() -> str:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    try:
        return "light" if os.path.basename(os.readlink(os.path.join(state, "just-os", "theme"))) == "light" else "dark"
    except OSError:
        return "dark"


def setup_colours() -> None:
    """The exact colours where the terminal can redefine them, else the nearest ANSI ones."""
    if not curses.has_colors():
        return
    curses.use_default_colors()
    palette = PALETTES[theme()]
    names = [n for n in palette if n != "sel"]
    if curses.can_change_color() and curses.COLORS >= 32 and curses.COLOR_PAIRS > 2 * len(names):
        slot = {n: 16 + k for k, n in enumerate(palette)}
        for n, rgb in palette.items():
            curses.init_color(slot[n], *(int(rgb[k:k + 2], 16) * 1000 // 255 for k in (0, 2, 4)))
        for sel, bg in ((False, -1), (True, slot["sel"])):
            for n in names:
                pair = len(LOOK) + 1
                curses.init_pair(pair, slot[n], bg)
                LOOK[n, sel] = curses.color_pair(pair)
        return
    ansi = {"blue": curses.COLOR_BLUE, "green": curses.COLOR_GREEN, "yellow": curses.COLOR_YELLOW,
            "red": curses.COLOR_RED, "magenta": curses.COLOR_MAGENTA}
    for pair, (n, c) in enumerate(ansi.items(), 1):
        curses.init_pair(pair, c, -1)
        LOOK[n, False] = curses.color_pair(pair)
    LOOK["muted", False] = LOOK["dim", False] = curses.A_DIM


def look(name: str, sel: bool = False, bold: bool = False) -> int:
    attr = LOOK.get((name, sel), curses.A_REVERSE if sel else LOOK.get((name, False), 0))
    return attr | (curses.A_BOLD if bold else 0)


def put(scr, y: int, x: int, s: str, attr: int = 0) -> int:
    """Write inside the two-column side padding, cut with an ellipsis; returns the column after `s`."""
    h, w = scr.getmaxyx()
    room = w - 2 - x
    if 0 <= y < h and room > 0:
        scr.addnstr(y, x, s if len(s) <= room else s[:room - 1] + "…", room, attr)
    return x + len(s)


def select_row(scr, y: int) -> None:
    """The selected row's background, with the blue bar at the left edge."""
    h, w = scr.getmaxyx()
    if 0 <= y < h and w > 4:
        scr.addnstr(y, 1, " " * (w - 2), w - 2, look("fg", True))
        scr.addnstr(y, 0, "▌", 1, look("blue"))


def rule(scr, y: int, title: str) -> None:
    """A section heading: ─ title ──────."""
    w = scr.getmaxyx()[1]
    x = put(scr, y, 2, "─ ", look("dim"))
    x = put(scr, y, x, title, look("muted"))
    if x < w - 3:
        put(scr, y, x, " " + "─" * max(0, w - 3 - x), look("dim"))


def wrap(text: str, width: int) -> list[tuple[int, int]]:
    """The screen rows of `text` as (start, end) slices: broken at newlines and after spaces, long words cut."""
    rows, start = [], 0
    for line in text.split("\n"):
        a, end = start, start + len(line)
        while end - a > width:
            cut = text.rfind(" ", a, a + width)
            cut = a + width if cut < 0 else cut + 1
            rows.append((a, cut))
            a = cut
        rows.append((a, end))
        start = end + 1
    return rows


def row_of(rows: list[tuple[int, int]], pos: int) -> int:
    return max(n for n, (a, _) in enumerate(rows) if a <= pos)


def row_move(text: str, pos: int, width: int, key: str) -> int:
    """The cursor after "up", "down", "home" or "end" in the wrapped text."""
    rows = wrap(text, width)
    k = row_of(rows, pos)
    col = pos - rows[k][0]
    k = max(0, min(len(rows) - 1, k + {"up": -1, "down": 1}.get(key, 0)))
    a, b = rows[k]
    # in a row that goes on in the next one, the position after its last character is the next row's start
    last = b - 1 if k + 1 < len(rows) and rows[k + 1][0] == b else b
    return a if key == "home" else last if key == "end" else min(a + col, last)


def day_name(iso: str) -> str:
    """"Fri 2026-12-25" (English, whatever the locale)."""
    d = date.fromisoformat(iso[:10])
    return f"{('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[d.weekday()]} {d.isoformat()}"


def clock(iso: str) -> str:
    """A UTC reminder time as local "Fri 2026-12-25 17:00"."""
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    return f"{day_name(t.date().isoformat())} {t:%H:%M}"


def summary(text: str, fields: dict) -> str:
    """The text and what was read out of it, for the message line."""
    from . import quickadd  # imported here: keeps startup fast (see test_startup)

    out = [text]
    if fields.get("due"):
        out.append(f"due {day_name(fields['due'])}")
    if remind := fields.get("remind_at") or fields.get("remind"):
        out.append(f"remind {clock(remind)[-5:]}")
    if fields.get("repeat"):
        out.append(f"repeats {quickadd.describe(fields['repeat']).lower()}")
    if fields.get("store"):
        out.append(f"@ {fields['store']}")
    return " · ".join(out + [f"#{t}" for t in fields.get("tags") or []])


def date_hint(found: dict | None, rep: dict | None, today: date) -> list[tuple[str, str]]:
    """(label, value) pairs saying what the phrases found in the editor will set."""
    if not found and not rep:
        return []
    from . import quickadd  # imported here: keeps startup fast (see test_startup)

    d = date.fromisoformat(found["due"] if found else quickadd.first_occurrence(rep["rule"], today))
    year = "" if d.year == today.year else f".{d.year}"
    out = [("due ", f"{day_name(d.isoformat())[:3]} {d.day}.{d.month}{year}")]
    if found and (at := found["remind"]):
        out.append(("remind ", f"{at.hour}:{at.minute:02}"))
    if rep:
        out.append(("repeats ", quickadd.describe(rep["rule"]).lower()))
    return out


def put_marked(scr, y: int, x: int, text: str, a: int, b: int, spans: list[tuple[int, int]]) -> None:
    """text[a:b] at (y, x), the parts inside `spans` in yellow and underlined."""
    cuts = sorted({a, b, *(p for span in spans for p in span if a < p < b)})
    for lo, hi in zip(cuts, cuts[1:]):
        marked = any(s <= lo < e for s, e in spans)
        x = put(scr, y, x, text[lo:hi].replace("\t", " "),
                look("yellow") | curses.A_UNDERLINE if marked else look("fg"))


def put_hint(scr, y: int, x: int, hint: list[tuple[str, str]]) -> None:
    for n, (label, value) in enumerate(hint):
        x = put(scr, y, x, (" · " if n else "") + label, look("muted"))
        x = put(scr, y, x, value, look("yellow"))


# ---- server ---------------------------------------------------------------

class Failed(Exception):
    pass


class SignedOut(Failed):
    pass


def call(server: str, token: str | None, method: str, path: str, body=None, timeout: float = 15):
    import urllib.error  # imported here: keeps startup fast (see test_startup)
    import urllib.request  # imported here: keeps startup fast (see test_startup)

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(server + path, data=data, method=method)
    req.add_header("content-type", "application/json")
    if token:
        req.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            if r.status == 202:
                raise Failed("this is the public address; use the tailnet address")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SignedOut("not signed in: run  jd login") from e
        try:
            detail = json.loads(e.read()).get("detail")
        except Exception:  # noqa: BLE001 - any unreadable body
            detail = None
        raise Failed(detail if isinstance(detail, str) else f"server answered {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Failed(f"server not reachable ({type(e).__name__})") from e
    return json.loads(raw) if raw else {}


def cache_path() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "just-do" / "tasks.json"


def download(server: str, token: str) -> dict:
    me = call(server, token, "GET", "/api/me")
    s = call(server, token, "POST", "/api/sync", {"since": 0, "pull": True, "changes": []}, timeout=30)
    keep = set(s.get("list_ids") or [])
    bought: dict[str, list[str]] = {}  # list id -> the stores of its done items, for the store picker's order
    for i in s.get("items", []):
        if i.get("done") and i.get("store") and not i.get("deleted"):
            bought.setdefault(i["list_id"], []).append(i["store"])
    try:
        store_set = call(server, token, "GET", "/api/store-set")
    except Failed:
        store_set = []
    data = {
        "me": {k: me.get(k) for k in ("id", "contexts", "tasks_id", "display_name", "today_on", "areas")} | {"inbox_id": s.get("inbox_id")},
        "lists": [l for l in s.get("lists", []) if not l.get("deleted") and l["id"] in keep],
        "items": [i for i in s.get("items", []) if not i.get("deleted") and not i.get("done")],
        "bought": {k: v for k, v in bought.items() if k in keep},
        "store_set": store_set if isinstance(store_set, list) else [],
    }
    p = cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")  # `jd --notify` writes the same cache
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, p)
    return data


def load_cache() -> dict | None:
    try:
        return json.loads(cache_path().read_text())
    except (OSError, ValueError):
        return None


def area_path() -> Path:
    return cache_path().with_name("jd.json")


def load_area() -> str:
    """The area picked on this machine, '' for All."""
    try:
        return str(json.loads(area_path().read_text()).get("area") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def save_area(key: str) -> None:
    try:
        area_path().parent.mkdir(parents=True, exist_ok=True)
        area_path().write_text(json.dumps({"area": key}))
    except OSError:
        pass  # only the remembered choice is lost


# ---- the views (the same rules as the app) ----------------------------------

def fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if not unicodedata.combining(c))


def split_stores(value: str | None) -> list[str]:
    """An item's `store` text holds several stores joined with ", " (as web/todo/parse.js)."""
    out: dict[str, str] = {}
    for part in (value or "").split(","):
        if name := part.strip():
            out.setdefault(name.lower(), name)
    return list(out.values())


def join_stores(names: list[str]) -> str | None:
    return ", ".join(split_stores(",".join(names))) or None


def context_keys(contexts: list[dict]) -> dict[str, str]:
    """Letter for each context key: its first letter, on a clash the next free letter of its name; never 'a'."""
    used, out = {"a"}, {}
    for c in contexts:
        for ch in fold(c.get("name") or ""):
            if ch.isalpha() and ch not in used:
                used.add(ch)
                out[c["key"]] = ch
                break
    return out


class Model:
    def __init__(self, data: dict):
        self.me = data.get("me") or {}
        self.lists = {l["id"]: l for l in data.get("lists", [])}
        self.items = {i["id"]: i for i in data.get("items", [])}
        self.bought = data.get("bought") or {}
        self.store_set = data.get("store_set") or []

    def task_list(self, i) -> bool:
        l = self.lists.get(i.get("list_id"))
        return bool(l) and l.get("kind") == "tasks"

    def own(self, l) -> bool:
        return len(l.get("members") or []) <= 1

    def inbox_id(self) -> str | None:
        if self.me.get("inbox_id") in self.lists:  # as in the app; it may be shared
            return self.me["inbox_id"]
        ls = sorted(self.lists.values(), key=lambda l: l.get("position") or 0)
        for l in ls:
            if l.get("kind") == "tasks" and l.get("name", "").lower() == "inbox" and self.own(l):
                return l["id"]
        return next((l["id"] for l in ls if l.get("kind") == "tasks"), None)

    def parent(self, i):
        p = self.items.get(i.get("parent_id") or "")
        return p if p and p.get("list_id") == i.get("list_id") and not p.get("parent_id") else None

    def kids(self, pid):
        ks = [i for i in self.items.values() if i.get("parent_id") == pid and self.parent(i)]
        return sorted(ks, key=lambda k: (k.get("position") or 0, k.get("created_at") or 0))

    def children(self) -> dict[str, list[dict]]:
        """`kids` of every parent in one pass, for the screens that ask about all items."""
        out: dict[str, list[dict]] = {}
        for i in self.items.values():
            if self.parent(i):
                out.setdefault(i["parent_id"], []).append(i)
        for ks in out.values():
            ks.sort(key=lambda k: (k.get("position") or 0, k.get("created_at") or 0))
        return out

    @staticmethod
    def state(i) -> str:
        return i.get("state") or "normal"

    def hidden_by_parent(self, i) -> bool:
        p = self.parent(i)
        return bool(p) and self.state(p) == "later"

    def is_project(self, i, children: dict | None = None) -> bool:
        l = self.lists.get(i.get("list_id"))
        own = bool(l) and (l["id"] == self.me.get("tasks_id") or l["id"] == self.inbox_id())
        return (self.task_list(i) and not self.parent(i) and own and (i.get("kind") == "project"
                or bool(self.kids(i["id"]) if children is None else children.get(i["id"]))))

    def views(self) -> list[tuple]:
        """The screens, as in the app: Today only when the user turned it on."""
        return [v for v in VIEWS if v[0] != "today" or self.me.get("today_on")]

    def areas(self) -> list[dict]:
        a = self.me.get("areas")
        return a if isinstance(a, list) else DEFAULT_AREAS

    def area_of(self, i) -> str | None:
        """A project step belongs to its project's area; anything else to its own."""
        return (self.parent(i) or i).get("area")

    def view(self, name: str, area: str = "") -> list[dict]:
        """The items of a screen (the lists, for Lists); `area` filters every screen but the Inbox and Lists
        ('' or a removed area is All)."""
        if name == "lists":
            return self.kept_lists()
        out = self._view(name)
        if name == "inbox" or not any(a["key"] == area for a in self.areas()):
            return out
        return [i for i in out if self.area_of(i) == area]

    def _view(self, name: str) -> list[dict]:
        order = lambda i: (i.get("position") or 0, i.get("created_at") or 0)  # noqa: E731
        if name == "inbox":
            ib = self.inbox_id()
            return sorted((i for i in self.items.values() if i.get("list_id") == ib and not i.get("parent_id")), key=order)
        if name == "today":
            today = date.today().isoformat()
            out = [i for i in self.items.values() if self.task_list(i) and self.state(i) != "later" and not self.hidden_by_parent(i)
                   and ((i.get("due") and i["due"][:10] <= today) or (self.state(i) == "waiting" and (i.get("state_date") or "9") <= today))]
            return sorted(out, key=lambda i: ((i.get("due") or i.get("state_date") or ""), *order(i)))
        tree = self.children()
        if name == "projects":
            return sorted((i for i in self.items.values() if self.state(i) != "later" and not i.get("done") and self.is_project(i, tree)), key=order)
        # next: the next actions of To do projects, then single To do tasks of the Tasks list
        todo = lambda k: self.state(k) == "normal"  # noqa: E731
        out = []
        for p in sorted((i for i in self.items.values() if self.state(i) == "normal" and self.is_project(i, tree)), key=order):
            steps = [k for k in tree.get(p["id"], []) if todo(k)]
            out += steps if p.get("parallel") else steps[:1]
        tid = self.me.get("tasks_id")
        out += sorted((i for i in self.items.values() if i.get("list_id") == tid and todo(i) and not self.parent(i)
                       and not self.is_project(i, tree) and i.get("kind") != "reference"), key=order)
        return out

    def kept_lists(self) -> list[dict]:
        """As the app's Lists screen: every list except the Inbox and the Tasks list, pinned order, then name."""
        skip = (self.inbox_id(), self.me.get("tasks_id"))

        def order(l):
            pin = l.get("pin_pos")
            return ((l.get("position") or 0) if pin is None else pin, fold(l.get("name") or ""))

        return sorted((l for l in self.lists.values() if l["id"] not in skip), key=order)

    def shopping(self, i) -> bool:
        return (self.lists.get(i.get("list_id")) or {}).get("kind") == "shopping"

    def list_items(self, lid: str) -> list[dict]:
        """A list's open top-level items: waiting ones last (Someday and reference items are not shown)."""
        out = (i for i in self.items.values() if i.get("list_id") == lid and not i.get("done") and not self.parent(i)
               and i.get("kind") != "reference" and self.state(i) != "later")
        return sorted(out, key=lambda i: (self.state(i) == "waiting", i.get("position") or 0, i.get("created_at") or 0))

    def list_rows(self, lid: str) -> list[tuple[str, dict]]:
        """(heading, item) in the app's order: groups by first #tag; then the rest, in a shopping list by store
        (an item with two stores is in both; "No store" last). '' is no heading."""
        items = self.list_items(lid)
        out = []
        tagged = [i for i in items if i.get("tags")]
        out += [("#" + i["tags"][0], i) for i in sorted(tagged, key=lambda i: fold(i["tags"][0]))]
        rest = [i for i in items if not i.get("tags")]
        if (self.lists.get(lid) or {}).get("kind") != "shopping":
            return out + [("no tag" if tagged else "", i) for i in rest]
        groups: dict[str, tuple[str, list]] = {}
        for i in rest:
            for name in split_stores(i.get("store")) or [""]:
                groups.setdefault(name.lower(), (name or "No store", []))[1].append(i)
        for key in sorted(groups, key=lambda k: (k == "", fold(k))):
            name, its = groups[key]
            out += [(name, i) for i in its]
        return out

    def store_choices(self, lid: str) -> list[str]:
        """The store picker's names: those used in this list (most used first, bought items count too), then those of
        other shopping lists, then the rest of the user's store set (the web app's store sheet)."""
        here: dict[str, int] = {}
        other: dict[str, int] = {}
        names = {n.lower(): n for n in self.store_set}  # the spelling shown
        shops = {k for k, l in self.lists.items() if l.get("kind") == "shopping"}
        used = [(i.get("list_id"), i.get("store")) for i in self.items.values()]
        used += [(k, v) for k, values in self.bought.items() for v in values]
        for l, value in used:
            if l in shops:
                for n in split_stores(value):
                    names.setdefault(n.lower(), n)
                    counts = here if l == lid else other
                    counts[n.lower()] = counts.get(n.lower(), 0) + 1
        order = lambda counts: sorted(counts, key=lambda k: (-counts[k], fold(k)))  # noqa: E731
        keys = dict.fromkeys([*order(here), *order(other), *(n.lower() for n in self.store_set)])
        return [names[k] for k in keys]

    def next_without_store(self, order: list[str], at: int) -> str | None:
        """The first item after row `at` of `order` (item ids in display order, wrapping) that has no store."""
        for iid in order[at + 1:] + order[:at]:
            i = self.items.get(iid)
            if i and iid != order[at] and not split_stores(i.get("store")):
                return iid
        return None

    # moving a task (the same targets and fields as the app's "Move to project" and "Move to" sheets)
    def move_targets(self, i, area: str = "") -> list[tuple[str, str, str]]:
        """(kind, id, name) for the move picker: open projects, "No project", the user's own task lists; for a
        shopping item also the other shopping lists."""
        out = []
        parent = self.parent(i)
        plain = self.task_list(i) and not self.is_project(i) and not self.kids(i["id"]) and i.get("kind") != "reference"
        if plain:  # a project or a task with subtasks cannot become a step
            out += [("project", p["id"], p.get("name") or p.get("text") or "") for p in self.view("projects", area)
                    if p["id"] != i["id"] and not (parent and p["id"] == parent["id"])]
        if parent:
            out.append(("none", "", "No project"))
        out += [("list", l["id"], l.get("name") or "") for l in sorted(self.lists.values(), key=lambda l: l.get("position") or 0)
                if (l.get("kind") == "tasks" and (self.own(l) or l["id"] == self.inbox_id())  # the Inbox may be shared
                    or l.get("kind") == "shopping" and self.shopping(i))
                and l["id"] != i.get("list_id")]
        return out

    def move_fields(self, i, kind: str, target: str, now: int) -> dict:
        """The fields the app sends for a move. A project's steps follow it to a list on the server."""
        if kind == "project":  # the task becomes the last step
            last = max([now, *(k.get("position") or 0 for k in self.kids(target))])
            return {"parent_id": target, "list_id": self.items[target]["list_id"], "position": last + 1000}
        if kind == "none":  # out of a project: to single tasks, as "Not in a project"; a subtask stays in its list
            tasks_id = self.me.get("tasks_id")
            to = {"list_id": tasks_id} if tasks_id and (self.parent(i) or {}).get("kind") == "project" else {}
            return {"parent_id": None, **to, "position": now}
        return {"list_id": target, **({"parent_id": None} if i.get("parent_id") else {})}


# ---- dates ------------------------------------------------------------------

WEEKDAYS = {name: n for n, names in enumerate(
    ("mon monday", "tue tues tuesday", "wed weds wednesday", "thu thur thurs thursday", "fri friday",
     "sat saturday", "sun sunday")) for name in names.split()}


def parse_due(text: str, today: date) -> str | None:
    """The date in `text` as yyyy-mm-dd, None when it is not a date (the date rules of web/todo/dates.js)."""
    s = " ".join(text.lower().split())
    days = lambda n: (today + timedelta(days=n)).isoformat()  # noqa: E731
    try:
        if s in ("today", "tod", "tonight"):
            return days(0)
        if s in ("tomorrow", "tom", "tmrw", "tmr"):
            return days(1)
        if s == "next week":
            return days(7 - today.weekday())
        if (wd := WEEKDAYS.get(s.removeprefix("next "))) is not None:
            return days((wd - today.weekday()) % 7 or 7)
        if m := re.fullmatch(r"in (\d+|an?) (day|week)s?", s):
            n = int(m[1]) if m[1].isdigit() else 1
            return days(n * (7 if m[2] == "week" else 1))
        if re.fullmatch(r"\d{4}-\d\d-\d\d", s):
            return date.fromisoformat(s).isoformat()
        if m := re.fullmatch(r"(\d{1,2})(?:\.\s*(\d{1,2})\.?(?:\s*(\d{4}))?|/(\d{1,2})(?:/(\d{4}))?)", s):
            day, month, year = int(m[1]), int(m[2] or m[4]), m[3] or m[5]
            d = date(int(year or today.year), month, day)
            if not year and d < today:  # without a year: the next one that is not in the past
                d = d.replace(year=d.year + 1)
            return d.isoformat()
    except (ValueError, OverflowError):
        pass
    return None


def read_when(text: str, now: datetime) -> tuple[str, datetime | None] | None:
    """The whole of `text` as a date with an optional time: (due, local reminder or None); None when it is neither.

    Dates as in `parse_due`, times and combined phrases as in quick add; "tomorrow 14" and "25.12 8:30" also work.
    """
    from . import quickadd  # imported here: keeps startup fast (see test_startup)

    def phrase(s: str) -> dict | None:
        found = quickadd.find_date(s, now)
        return found if found and (found["start"], found["end"]) == (0, len(s)) else None

    def day(s: str) -> str | None:
        if due := parse_due(s, now.date()):
            return due
        found = phrase(s)
        return found["due"] if found and not found["remind"] else None

    words = text.split()
    s = " ".join(words)
    if due := day(s):
        return due, None
    if found := phrase(s):
        return found["due"], found["remind"]
    for n in (1, 2):  # a date, then the time: "14", "8:30", "at 9", "9 pm"
        head, tail = " ".join(words[:-n]), " ".join(words[-n:])
        at = phrase(tail) or phrase(f"at {tail}")
        if head and at and at["remind"] and (due := day(head)):
            return due, datetime.combine(date.fromisoformat(due), at["remind"].time())
    return None


# ---- screen -------------------------------------------------------------------

class App:
    def __init__(self, server: str, token: str):
        self.server, self.token = server, token
        cached = load_cache()
        self.model = Model(cached or {})
        self.loaded = cached is not None
        self.view = "next"
        self.ctx = ""
        self.area = load_area()
        self.project: str | None = None  # the project whose steps are open
        self.list_id: str | None = None  # the list whose items are open
        self.cur = 0
        self.msg = "" if cached else "Loading…"
        self.help = False  # the full key list is shown
        self.detail: str | None = None  # the task whose details are open
        self.scroll = 0  # in the details
        self.lock = threading.Lock()
        self.dirty = True

    @property
    def msg(self) -> str:
        """The bottom line's message; "" for none."""
        return self._msg[0]

    @msg.setter
    def msg(self, text: str):
        stays = not text or isinstance(text, Err) or text in BUSY
        self._msg = (text, None if stays else time.monotonic() + MESSAGE_SECONDS)  # one value: threads set it too

    def expire_msg(self) -> bool:
        """Drop a message whose time is up; True when the screen has to be drawn again."""
        until = self._msg[1]
        if until is None or time.monotonic() < until:
            return False
        self.msg = ""
        return True

    # background work
    def refresh(self):
        def run():
            try:
                data = download(self.server, self.token)
                with self.lock:
                    self.model, self.loaded = Model(data), True
                    if self.msg in BUSY:  # the result of a change stays for its own time
                        self.msg = ""
            except Failed as e:
                with self.lock:
                    self.msg = Err(e)
            self.dirty = True
        threading.Thread(target=run, daemon=True).start()

    def write(self, fn, ok: str):
        def run():
            try:
                fn()
                self.msg = ok
            except Failed as e:
                self.msg = Err(f"Not saved: {e}")
            self.dirty = True
            self.refresh()
        threading.Thread(target=run, daemon=True).start()

    def rows(self) -> list[dict]:
        if self.project:
            if self.project in self.model.items:
                return [k for k in self.model.kids(self.project) if not k.get("done")]
            self.project = None  # done or deleted elsewhere
        if self.list_id:
            if self.list_id in self.model.lists:
                return [i for _, i in self.model.list_rows(self.list_id)]
            self.list_id = None  # deleted or left elsewhere
        rs = self.model.view(self.view, self.area)
        if self.view == "next" and self.ctx:
            rs = [i for i in rs if not i.get("context") or i["context"] == self.ctx]
        return rs

    def counts(self):
        return {v: len(self.model.view(v, self.area)) for v, _, _ in self.model.views()}

    def go(self, view: str):
        self.view, self.project, self.list_id, self.cur = view, None, None, 0

    def open_project(self, pid: str):
        self.view, self.project, self.list_id, self.cur = "projects", pid, None, 0

    def open_list(self, lid: str):
        self.view, self.project, self.list_id, self.cur = "lists", None, lid, 0

    def project_of(self, i: dict) -> dict | None:
        """The project the task is a step of, if any."""
        p = self.model.parent(i)
        return p if p and self.model.is_project(p) else None

    def goto_project(self, i: dict):
        """Open the task's project, with the cursor on the task."""
        p = self.project_of(i)
        if not p:
            self.msg = "Not in a project"
            return
        self.detail = None
        self.open_project(p["id"])
        self.cur = next((n for n, k in enumerate(self.rows()) if k["id"] == i["id"]), 0)

    def back(self):
        """From a project's steps or a list's items back, with the cursor on that project or list."""
        pid, self.project, self.list_id = self.project or self.list_id, None, None
        self.cur = next((n for n, i in enumerate(self.rows()) if i["id"] == pid), 0)

    def cycle_area(self):
        keys = [a["key"] for a in self.model.areas()]
        if not keys:
            return
        ring = ["", *keys]
        now = self.area if self.area in ring else ""
        self.area = ring[(ring.index(now) + 1) % len(ring)]
        if not self.project and self.view != "lists":
            self.cur = 0
        save_area(self.area)

    # drawing
    def help_pairs(self) -> list[tuple[str, str]]:
        if self.view == "lists" and not self.list_id:
            keys = [("⏎", "open")]
        elif self.view == "projects" and not self.project:
            keys = [("⏎", "open"), ("e", "edit")]
        else:
            due = [] if (self.model.lists.get(self.list_id) or {}).get("kind") == "shopping" else [("d", "due")]
            keys = [("x", "done"), ("e", "edit"), *due, ("m", "move")]
            if (self.model.lists.get(self.list_id) or {}).get("kind") == "shopping":
                keys.append(("s", "store"))
            rs = self.rows()
            if not self.project and 0 <= self.cur < len(rs) and self.project_of(rs[self.cur]):
                keys.append(("o", "project"))
        back = [("esc", "back")] if self.project or self.list_id else []
        return [("j/k", "move"), *keys, ("a", "add"), *back, ("?", "keys"), ("q", "quit")]

    def draw_header(self, scr):
        w = scr.getmaxyx()[1]
        x = put(scr, 1, 2, ICON, look("blue")) + 2
        cn = self.counts()
        for v, name, key in self.model.views():
            x = put(scr, 1, x, name, look("blue", bold=True) if v == self.view else look("fg")) + 1
            x = put(scr, 1, x, str(cn[v]), look("muted")) + 1
            x = put(scr, 1, x, f"g{key}", look("dim")) + 3
        if self.model.areas():
            picked = next((a["name"] for a in self.model.areas() if a["key"] == self.area), "") or "All"
            ax = max(x, w - 4 - len(picked))
            put(scr, 1, put(scr, 1, ax, picked, look("muted")) + 1, "A", look("dim"))

    def draw(self, scr):
        scr.erase()
        h, w = scr.getmaxyx()
        if self.help:
            put(scr, 1, 2, "Keys", look("fg", bold=True))
            for y, (key, what) in enumerate(KEYS[:max(0, h - 4)], 3):
                put(scr, y, 2, key, look("fg"))
                put(scr, y, 18, what, look("muted"))
            scr.refresh()
            return
        if self.detail:
            if self.detail in self.model.items:
                self.draw_detail(scr)
                return
            self.detail = None  # done or deleted elsewhere
        self.draw_header(scr)
        top = 3
        ctxs = self.model.me.get("contexts") or []
        if self.view == "next" and ctxs:
            keys = context_keys(ctxs)
            x = 2
            for k, name in [("", "All"), *[(c["key"], c["name"]) for c in ctxs]]:
                x = put(scr, top, x, name, look("green", bold=True) if k == self.ctx else look("muted"))
                letter = "a" if not k else keys.get(k)
                if letter:
                    x = put(scr, top, x + 1, f"c{letter}", look("dim"))
                x += 3
            top += 2
        rs = self.rows()
        groups = [""] * len(rs)  # the heading each row is under
        if self.project:
            pr = self.model.items[self.project]
            put(scr, top, 2, pr.get("name") or pr.get("text") or "", look("fg") | curses.A_BOLD)
            top += 2  # the title, then a blank row; store and tag groups below use rules
        elif self.list_id:
            put(scr, top, 2, self.model.lists[self.list_id].get("name") or "", look("fg") | curses.A_BOLD)
            top += 2
            groups = [g for g, _ in self.model.list_rows(self.list_id)]
        lines: list[tuple[str, int]] = []  # (heading, -1) or ('', row number)
        for n, g in enumerate(groups):
            if g and (not n or g != groups[n - 1]):
                lines.append((g, -1))
            lines.append(("", n))
        self.cur = max(0, min(self.cur, len(rs) - 1))
        room = max(1, h - 3 - top)  # a blank row, the help line and the bottom padding stay free
        start = max(0, next((k for k, (_, n) in enumerate(lines) if n == self.cur), 0) - room + 1)
        if not rs and self.loaded:
            put(scr, top, 2, "Nothing here.", look("muted"))
        names = {c["key"]: c["name"] for c in ctxs}
        today = date.today().isoformat()
        for yy, (heading, n) in enumerate(lines[start:start + room], top):
            if n < 0:
                rule(scr, yy, heading)
                continue
            i = rs[n]
            sel = n == self.cur
            if sel:
                select_row(scr, yy)
            text = look("fg", sel, bold=sel)
            if self.view == "lists" and not self.list_id:
                xx = put(scr, yy, 2, i.get("name") or "", text) + 2
                xx = put(scr, yy, xx, str(len(self.model.list_items(i["id"]))), look("muted", sel)) + 2
                if not self.model.own(i):
                    put(scr, yy, xx, "shared", look("dim", sel))
                continue
            p = self.model.parent(i)
            if self.view == "projects" and not self.project:
                xx = put(scr, yy, 2, i.get("name") or i.get("text") or "", text) + 2
                steps = [k for k in self.model.kids(i["id"]) if not k.get("done") and self.model.state(k) == "normal"]
                xx = put(scr, yy, xx, str(len(steps)), look("muted", sel)) + 2
                if steps:
                    put(scr, yy, xx, steps[0].get("text") or "", look("blue", sel))
                continue
            xx = 2
            if p and not self.project:
                xx = put(scr, yy, xx, (p.get("name") or p.get("text") or "") + " › ", look("blue", sel))
            xx = put(scr, yy, xx, i.get("text") or "", text) + 2
            extra = []
            if i.get("store") and groups[n].startswith("#"):  # else the heading says the store
                extra.append((i["store"], "muted"))
            if i.get("due"):
                late = i["due"][:10] < today
                extra.append((("late " if late else "") + i["due"][:10], "red" if late else "yellow"))
            if self.model.state(i) == "waiting":
                extra.append(("waiting" + (f" {i['waiting_for']}" if i.get("waiting_for") else ""), "magenta"))
            if self.project and self.model.state(i) == "later":
                extra.append(("someday", "muted"))
            if names.get(i.get("context")):
                extra.append(("@" + names[i["context"]], "green"))
            for t, colour in extra:
                xx = put(scr, yy, xx, t, look(colour, sel)) + 2
        self.draw_foot(scr, self.help_pairs())
        scr.refresh()

    def draw_foot(self, scr, pairs: list[tuple[str, str]]) -> None:
        """The message, else the key line."""
        h = scr.getmaxyx()[0]
        if self.msg:
            put(scr, h - 2, 2, self.msg, look("red" if isinstance(self.msg, Err) else "fg"))
            return
        x = 2
        for key, what in pairs:
            x = put(scr, h - 2, put(scr, h - 2, x, key, look("fg")) + 1, what, look("muted")) + 2

    def heading(self, i: dict) -> str:
        """The project's name, else the list's."""
        p = self.model.parent(i)
        if p:
            return p.get("name") or p.get("text") or ""
        return (self.model.lists.get(i.get("list_id")) or {}).get("name") or ""

    def detail_lines(self, i: dict, width: int) -> list[list[tuple[int, str, int]]]:
        """The details as screen rows of (column, text, attribute)."""
        from . import quickadd  # imported here: keeps startup fast (see test_startup)

        m = self.model
        text = i.get("text") or ""
        out = [[(2, text[a:b], look("fg", bold=True))] for a, b in wrap(text, width)] + [[]]
        fields = []
        shop = m.shopping(i)
        if shop and i.get("store"):
            fields.append(("Store", i["store"], "fg"))
        if i.get("due") and not shop:
            late = i["due"][:10] < date.today().isoformat()
            fields.append(("Due", day_name(i["due"]) + (" · late" if late else ""), "red" if late else "yellow"))
        if i.get("remind_at") and not shop:
            fields.append(("Remind", clock(i["remind_at"]), "fg"))
        ctx = next((c["name"] for c in m.me.get("contexts") or [] if c["key"] == i.get("context")), None)
        if ctx and not shop:
            fields.append(("Context", "@" + ctx, "green"))
        area = next((a["name"] for a in m.areas() if a["key"] == m.area_of(i)), None)
        if area and not shop:
            fields.append(("Area", area + (" · from the project" if m.parent(i) else ""), "fg"))
        if m.state(i) == "waiting" and not shop:
            who = f" for {i['waiting_for']}" if i.get("waiting_for") else ""
            when = f" · {day_name(i['state_date'])}" if i.get("state_date") else ""
            fields.append(("State", "waiting" + who + when, "magenta"))
        elif m.state(i) == "later" and not shop:
            fields.append(("State", "someday" + (f" · {day_name(i['state_date'])}" if i.get("state_date") else ""), "muted"))
        if i.get("repeat") and not shop:
            fields.append(("Repeat", quickadd.describe(i["repeat"]), "fg"))
        if i.get("tags"):
            fields.append(("Tags", " ".join(f"#{t}" for t in i["tags"]), "fg"))
        for label, value, colour in fields:
            for n, (a, b) in enumerate(wrap(value, max(1, width - 10))):
                out.append([(2, "" if n else label, look("muted")), (12, value[a:b], look(colour))])
        notes = (i.get("notes") or "").replace("\r", "").replace("\t", " ").strip("\n")
        if notes:
            out += [[], [(2, "Notes", look("muted"))]]
            out += [[(2, notes[a:b], look("fg"))] for a, b in wrap(notes, width)]
        return out

    def draw_detail(self, scr, refresh: bool = True) -> None:
        h, w = scr.getmaxyx()
        i = self.model.items[self.detail]
        rule(scr, 1, self.heading(i))
        lines = self.detail_lines(i, max(1, w - 4))
        room = max(1, h - 6)
        self.scroll = max(0, min(self.scroll, len(lines) - room))
        for y, line in enumerate(lines[self.scroll:self.scroll + room], 3):
            for x, text, attr in line:
                put(scr, y, x, text, attr)
        shop = self.model.shopping(i)
        due = [] if shop else [("d", "due")]
        area = [] if shop or self.model.parent(i) else [("a", "area")]
        project = [("o", "project")] if self.project_of(i) else []
        store = [("s", "store")] if shop else []
        self.draw_foot(scr, [("e", "edit"), ("n", "notes"), *due, ("m", "move"), *store, *area, *project, ("x", "done"), ("esc", "back")])
        if refresh:
            scr.refresh()

    def prompt(self, scr, label: str, initial: str = "", box: str | None = None,
               dropped: set[str] | None = None, read=None) -> str | None:
        """Line editor; the stripped text, or None when cancelled with Esc.

        On the help line, scrolling sideways; with `box` (a heading) on its own screen, wrapped over rows.
        With `dropped`, date and repeat phrases are marked once the text is changed; Ctrl+D adds them to `dropped`.
        With `read` (the due prompt), the whole text is marked when it gives a (due, reminder) pair.
        """
        from . import quickadd  # imported here: keeps startup fast (see test_startup)

        curses.curs_set(1)
        text, pos, off = initial, len(initial), 0
        while True:
            h, w = scr.getmaxyx()
            found = rep = None
            if dropped is not None and text != initial:
                now = datetime.now()
                found, rep = quickadd.detect(text, now, dropped)
            elif read and text != initial and (got := read(text, datetime.now())):
                found = {"start": 0, "end": len(text), "due": got[0], "remind": got[1]}
            hint = date_hint(found, rep, date.today())
            spans = [(m["start"], m["end"]) for m in (found, rep) if m]
            if box is None:
                drop = [("  ^d ", "keep as text")] if hint and dropped is not None else []
                wide = sum(len(a) + len(b) for a, b in hint + drop) + 3 * max(0, len(hint) - 1)
                beside = bool(hint) and w - 6 - len(label) - wide >= 20  # else the hint goes on the row below
                room = max(1, w - 4 - len(label) - (wide + 2 if beside else 0))
                off = max(min(off, pos), pos - room + 1)  # scroll so the cursor stays visible
                for y in (h - 2, h - 1):
                    scr.move(y, 0)
                    scr.clrtoeol()
                x = put(scr, h - 2, 2, label, look("muted"))
                put_marked(scr, h - 2, x, text, off, min(len(text), off + room), spans)
                if hint:
                    hy, hx = h - 2 if beside else h - 1, max(2, w - 2 - wide)
                    put_hint(scr, hy, hx, hint)
                    hx += wide - sum(len(a) + len(b) for a, b in drop)
                    if drop:
                        put(scr, hy, put(scr, hy, hx + 2, "^d", look("fg")) + 1, "keep as text", look("muted"))
                scr.move(h - 2, min(w - 1, x + pos - off))
            else:
                width = max(1, w - 5)  # one column stays free for the cursor at the end of a full row
                rows = wrap(text, width)
                k = row_of(rows, pos)
                room = max(1, h - 7)
                off = max(min(off, k), k - room + 1)
                scr.erase()
                rule(scr, 1, box)
                put(scr, 3, 2, label, look("muted"))
                shown = rows[off:off + room]
                for y, (a, b) in enumerate(shown, 4):
                    put_marked(scr, y, 2, text, a, b, spans)
                put_hint(scr, min(4 + len(shown) + 1, h - 3), 2, hint)
                keys = [("⏎", "save"), *([("^d", "keep as text")] if hint and dropped is not None else []), ("esc", "cancel")]
                x = 2
                for key, what in keys:
                    x = put(scr, h - 2, put(scr, h - 2, x, key, look("fg")) + 1, what, look("muted")) + 2
                scr.move(max(0, min(h - 1, 4 + k - off)), max(0, min(w - 1, 2 + pos - rows[k][0])))
            scr.refresh()
            try:
                ch = scr.get_wch()
            except curses.error:  # the 150 ms key timeout of the main loop
                continue
            if ch == curses.KEY_RESIZE:  # or the old prompt line stays where it was
                if box is None:
                    with self.lock:
                        self.draw(scr)
                continue
            if ch in ("\n", "\r", curses.KEY_ENTER):
                break
            if ch == "\x1b":
                text = None
                break
            if ch in ("\x7f", "\b", curses.KEY_BACKSPACE):
                if pos:
                    text, pos = text[:pos - 1] + text[pos:], pos - 1
            elif ch == curses.KEY_DC:
                text = text[:pos] + text[pos + 1:]
            elif ch == "\x15":  # Ctrl+U
                text, pos = "", 0
            elif ch == "\x04":  # Ctrl+D: the marked phrases stay plain text
                if dropped is not None:
                    dropped.update(m["phrase"].lower() for m in (found, rep) if m)
            elif ch == curses.KEY_LEFT:
                pos = max(0, pos - 1)
            elif ch == curses.KEY_RIGHT:
                pos = min(len(text), pos + 1)
            elif box is not None and ch in (curses.KEY_UP, curses.KEY_DOWN):
                pos = row_move(text, pos, width, "up" if ch == curses.KEY_UP else "down")
            elif ch in ("\x01", curses.KEY_HOME):
                pos = 0 if box is None else row_move(text, pos, width, "home")
            elif ch in ("\x05", curses.KEY_END):
                pos = len(text) if box is None else row_move(text, pos, width, "end")
            elif isinstance(ch, str) and ch.isprintable():
                text, pos = text[:pos] + ch + text[pos:], pos + 1
        curses.curs_set(0)
        return None if text is None else text.strip()

    def patch(self, item_id: str, fields: dict, ok: str):
        """Show the change at once, then send it."""
        with self.lock:
            if item_id in self.model.items:
                # PATCH calls the reminder time `remind`, the items call it `remind_at`
                self.model.items[item_id].update({"remind_at" if k == "remind" else k: v for k, v in fields.items()})
        self.write(lambda: call(self.server, self.token, "PATCH", f"/api/items/{item_id}", fields), ok)

    def edit_text(self, scr, i: dict, listing: bool, box: str | None = None):
        key = "name" if listing and i.get("name") else "text"  # a project row shows its name
        old = i.get(key) or ""
        dropped: set[str] = set()
        shop = self.model.shopping(i)  # no dates there, only @store and #tags
        new = self.prompt(scr, "Text" if box else "Edit: ", old, box, None if listing or shop else dropped)
        if not new or new == old.strip():
            return
        if listing:
            self.patch(i["id"], {key: new}, f"Saved: {new}")
            return
        from . import quickadd  # imported here: keeps startup fast (see test_startup)

        text, found = quickadd.parse_shopping(new) if shop else quickadd.parse(new, datetime.now(), dropped)
        if not text:
            return
        if "remind_at" in found:
            found["remind"] = found.pop("remind_at")
        if "tags" in found:
            found["tags"] = list(dict.fromkeys([*(i.get("tags") or []), *found["tags"]]))
        self.patch(i["id"], {"text": text, **found}, f"Saved: {summary(text, found)}")

    def edit_notes(self, scr, i: dict):
        old = (i.get("notes") or "").replace("\r", "")
        new = self.prompt(scr, "Notes", old, self.heading(i))
        if new is not None and new != old.strip():
            self.patch(i["id"], {"notes": new}, "Notes saved")

    def add(self, scr):
        import uuid  # imported here: keeps startup fast (see test_startup)

        from . import quickadd  # imported here: keeps startup fast (see test_startup)

        pr = self.model.items.get(self.project or "")
        dropped: set[str] = set()
        to = self.model.lists.get(self.list_id or "")
        shop = bool(to) and to.get("kind") == "shopping"
        label = "Add step: " if pr else f"Add to {to.get('name') if to else 'Inbox'}: "
        raw = self.prompt(scr, label, dropped=None if shop else dropped)
        lid = pr["list_id"] if pr else to["id"] if to else self.model.inbox_id()
        if not raw or not lid:
            return
        text, found = quickadd.parse_shopping(raw) if shop else quickadd.parse(raw, datetime.now(), dropped)
        if not text:
            return
        body = {"id": str(uuid.uuid4()), "list_id": lid, "text": text, **found, "ts": int(time.time() * 1000)}
        if pr:
            body["parent_id"] = pr["id"]
        with self.lock:
            self.model.items[body["id"]] = {**body, "position": body["ts"], "created_at": body["ts"]}
        self.write(lambda: call(self.server, self.token, "POST", "/api/items", body), f"Added: {summary(text, found)}")

    def done(self, i: dict):
        with self.lock:
            if not i.get("repeat"):
                self.model.items.pop(i["id"], None)
        self.write(lambda: call(self.server, self.token, "PATCH", f"/api/items/{i['id']}", {"done": True}),
                   f"Done: {i.get('text')}")

    def close_detail(self):
        """Back to the list, with the cursor on that task if it is still there."""
        tid, self.detail = self.detail, None
        rs = self.rows()
        if not (0 <= self.cur < len(rs) and rs[self.cur]["id"] == tid):  # a row can be under two stores
            self.cur = next((n for n, i in enumerate(rs) if i["id"] == tid), self.cur)

    def detail_key(self, scr, ch) -> bool:
        """A key in the details; False when it quits."""
        i = self.model.items.get(self.detail)
        if ch == "q":
            return False
        if i is None or ch in ("\x1b", "h", "\x7f", "\b", curses.KEY_BACKSPACE, curses.KEY_LEFT):
            self.close_detail()
        elif ch == "e":
            self.edit_text(scr, i, False, self.heading(i))
        elif ch == "n":
            self.edit_notes(scr, i)
        elif ch == "d" and not self.model.shopping(i):
            self.edit_due(scr, i)
        elif ch == "m":
            self.move(scr, i)
        elif ch == "s" and self.model.shopping(i):
            self.set_store(scr, i, advance=False)
        elif ch == "a" and not self.model.shopping(i):
            self.edit_area(scr, i)
        elif ch == "o":
            self.goto_project(i)
        elif ch == "x":
            self.done(i)
            self.close_detail()
        elif ch in ("j", curses.KEY_DOWN):
            self.scroll += 1
        elif ch in ("k", curses.KEY_UP):
            self.scroll -= 1
        elif ch == "?":
            self.help, self.msg = True, ""
        return True

    def edit_due(self, scr, i: dict):
        """Date, or date and time (which sets the reminder). As in the app, a date alone or an empty line leaves the
        reminder; an empty line on a task without a date clears it."""
        due_was, remind_was = (i.get("due") or "")[:10] or None, i.get("remind_at")
        old = due_was or ""
        if remind_was:
            at = datetime.fromisoformat(remind_was.replace("Z", "+00:00")).astimezone()
            old = f"{due_was or at.date().isoformat()} {at.hour}:{at.minute:02}"
        text = self.prompt(scr, "Due: ", old, read=read_when)
        if text is None or (text and text == old):
            return
        got = read_when(text, datetime.now()) if text else (None, None)
        if got is None:
            self.msg = Err(f"Not a date: {text}")
            return
        due, at = got
        name = i.get("text")
        if at:
            from . import quickadd  # imported here: keeps startup fast (see test_startup)

            remind = quickadd.utc_iso(at)
            self.patch(i["id"], {"due": due, "remind": remind}, f"Due {due} · remind {clock(remind)[-5:]}: {name}")
        elif not text and not due_was:
            if remind_was:
                self.patch(i["id"], {"remind": None}, f"No reminder: {name}")
        elif due != due_was:
            kept = f" · reminder kept, {clock(remind_was)}" if remind_was else ""
            self.patch(i["id"], {"due": due}, (f"Due {due}" if due else "No due date") + f"{kept}: {name}")

    def edit_area(self, scr, i: dict):
        """A small picker over the details. A project step has its project's area, so it offers none (as the app)."""
        if self.model.parent(i):
            self.msg = "A step's area is its project's"
            return
        now = i.get("area")
        choices = [(None, "No area"), *[(a["key"], a["name"]) for a in self.model.areas()]]
        if len(choices) == 1 and not now:
            return
        keys = [k for k, _ in choices]
        cur = keys.index(now) if now in keys else 0
        while True:
            self.draw_detail(scr, refresh=False)
            h, w = scr.getmaxyx()
            room = max(1, min(len(choices), h - 5))
            start = max(0, cur - room + 1)
            top = max(1, h - 4 - room)
            for y in range(top, h):
                scr.move(y, 0)
                scr.clrtoeol()
            rule(scr, top, "Area")
            for y, n in enumerate(range(start, start + room), top + 1):
                sel = n == cur
                if sel:
                    select_row(scr, y)
                key, name = choices[n]
                x = put(scr, y, 2, str(n) if n <= 9 else " ", look("dim", sel)) + 2
                x = put(scr, y, x, name, look("fg", sel, bold=sel)) + 1
                if key == now:
                    put(scr, y, x, "●", look("green", sel))
            x = 2
            for k, what in (("j/k", "move"), ("⏎", "pick"), ("esc", "cancel")):
                x = put(scr, h - 2, put(scr, h - 2, x, k, look("fg")) + 1, what, look("muted")) + 2
            scr.refresh()
            try:
                ch = scr.get_wch()
            except curses.error:
                continue
            if ch == "\x1b":
                return
            if ch in ("j", curses.KEY_DOWN):
                cur = min(cur + 1, len(choices) - 1)
            elif ch in ("k", curses.KEY_UP):
                cur = max(cur - 1, 0)
            elif ch in ("\n", "\r", curses.KEY_ENTER):
                break
            elif isinstance(ch, str) and ch in "0123456789" and int(ch) < len(choices):
                cur = int(ch)
                break
        key, name = choices[cur]
        if key != now:
            self.patch(i["id"], {"area": key}, f"Area {name}: {i.get('text')}" if key else f"No area: {i.get('text')}")

    def pick(self, scr, title: str, targets: list[tuple], label: str = "Move to: ", marked: set[str] = frozenset(),
             new=None, toggle: bool = False) -> tuple | None:
        """A list over the rows, narrowed by typing; the chosen (kind, id, name), or None on Esc.

        The ids in `marked` get the green dot. `new(text)` gives the entry offered first when no name is the typed
        text. With `toggle`, Space on an empty filter returns ("toggle", id, name).
        """
        curses.curs_set(1)
        text, cur, choice = "", None, None
        hints = {"project": "project", "list": "list"}
        while True:
            found = [t for t in targets if fold(text) in fold(t[2])]
            typed = new(text) if new else None
            if typed and not any(t[0] != "none" and fold(t[2]) == fold(typed[1]) for t in targets):
                found.insert(0, typed)
                if cur is None:  # the cursor starts on a match, so that "mer⏎" picks Mercator
                    cur = 1 if len(found) > 1 else 0
            cur = cur or 0
            cur = max(0, min(cur, len(found) - 1))
            scr.erase()
            h, w = scr.getmaxyx()
            put(scr, 1, 2, title, look("fg", bold=True))
            room = max(1, h - 6)
            start = max(0, cur - room + 1)
            if not found:
                put(scr, 3, 2, "No match.", look("muted"))
            for n, (kind, key, name) in enumerate(found[start:start + room]):
                sel = start + n == cur
                if sel:
                    select_row(scr, 3 + n)
                x = put(scr, 3 + n, 2, name, look("fg", sel, bold=sel)) + 2
                if key in marked:
                    put(scr, 3 + n, x - 1, "●", look("green", sel))
                put(scr, 3 + n, x, hints.get(kind, ""), look("muted", sel))
            x = put(scr, h - 2, 2, label, look("muted"))
            shown = text[-max(1, w - x - 3):]
            put(scr, h - 2, x, shown, look("fg"))
            if toggle and not text:
                xx = x + 3
                for k, what in (("⏎", "set"), ("space", "add/remove"), ("esc", "cancel")):
                    xx = put(scr, h - 2, put(scr, h - 2, xx, k, look("fg")) + 1, what, look("muted")) + 2
            scr.move(h - 2, max(0, min(w - 1, x + len(shown))))
            scr.refresh()
            try:
                ch = scr.get_wch()
            except curses.error:
                continue
            if ch == "\x1b":
                break
            if ch in ("\n", "\r", curses.KEY_ENTER):
                if found:
                    choice = found[cur]
                    break
            elif ch == " " and toggle and not text:
                if found and found[cur][0] == "store":
                    choice = ("toggle", *found[cur][1:])
                    break
            elif ch in (curses.KEY_DOWN, "\x0e"):  # Ctrl+N
                cur += 1
            elif ch in (curses.KEY_UP, "\x10"):  # Ctrl+P
                cur -= 1
            elif ch in ("\x7f", "\b", curses.KEY_BACKSPACE):
                text, cur = text[:-1], None
            elif ch == "\x15":  # Ctrl+U
                text, cur = "", None
            elif isinstance(ch, str) and ch.isprintable():
                text, cur = text + ch, None
        curses.curs_set(0)
        return choice

    def set_store(self, scr, i: dict, advance: bool):
        """The store picker. With `advance` (from the list), then on to the next item that has no store."""
        lid = i["list_id"]
        names = self.model.store_choices(lid)
        now = split_stores(i.get("store"))
        has = {n.lower() for n in now}
        targets = [("store", n, n) for n in names] + [("none", "", "No store")]

        def new(text):  # as the web app: no leading "@", no commas, a capital first letter
            name = " ".join(text.lstrip("@").replace(",", " ").split())
            return ("new", name[:1].upper() + name[1:], f'+ New store "{name[:1].upper() + name[1:]}"') if name else None

        choice = self.pick(scr, i.get("text") or "", targets, "Store: ",
                           {n for n in names if n.lower() in has}, new, toggle=True)
        if not choice:
            return
        kind, name, _ = choice
        if kind == "toggle":
            rest = [n for n in now if n.lower() != name.lower()]
            value = join_stores(rest if len(rest) < len(now) else [*now, name])
        else:
            value = join_stores([name])
        with self.lock:
            if i["id"] not in self.model.items:
                self.msg = Err("Not saved: changed elsewhere")
                return
            order = [r["id"] for r in self.rows()] if advance else []
            at = self.cur
        ok = f"{value or 'No store'}: {i.get('text')}"
        if value != join_stores(now):
            with self.lock:
                self.model.items[i["id"]]["store"] = value
        target, done = i["id"], False
        if advance and value and 0 <= at < len(order):
            with self.lock:
                found = self.model.next_without_store(order, at)
            target, done = found or i["id"], not found
        if advance:
            self.cur = next((n for n, r in enumerate(self.rows()) if r["id"] == target), self.cur)
        if done:
            ok = "All items have a store"
        self.msg = ok
        if value != join_stores(now):
            self.patch(i["id"], {"store": value}, ok)

    def move(self, scr, i: dict):
        targets = self.model.move_targets(i, self.area)
        choice = self.pick(scr, i.get("text") or "", targets)
        if not choice:
            return
        kind, target, name = choice
        with self.lock:
            m = self.model
            if i["id"] not in m.items or (kind == "project" and target not in m.items):
                self.msg = Err("Not moved: changed elsewhere")
                return
            i = m.items[i["id"]]
            now = int(time.time() * 1000)
            fields = m.move_fields(i, kind, target, now)
            kids = m.kids(i["id"])
            i.update(fields)
            for k in kids:
                k["list_id"] = i["list_id"]
        # sent as a sync change, like the app: PATCH /api/items has no position
        change = {"entity": "item", "id": i["id"], "ts": now, "fields": fields}

        def send():
            r = call(self.server, self.token, "POST", "/api/sync", {"since": 0, "pull": False, "changes": [change]})
            if r.get("rejected"):
                raise Failed(r["rejected"][0].get("reason") or "rejected")

        self.write(send, f"Moved to {name}: {i.get('text')}")

    def run(self, scr):
        curses.curs_set(0)
        setup_colours()
        scr.timeout(150)
        with self.lock:
            self.draw(scr)  # the cached data, before the download thread starts to import the network modules
        self.dirty = False
        self.refresh()
        pending = ""
        while True:
            if self.expire_msg():
                self.dirty = True
            if self.dirty:
                with self.lock:
                    self.draw(scr)
                self.dirty = False
            try:
                ch = scr.get_wch()
            except curses.error:
                continue
            self.dirty = True
            if self.help:  # any key closes the key list
                self.help = ch == curses.KEY_RESIZE
                continue
            if ch != curses.KEY_RESIZE and self.msg not in BUSY:
                self.msg = ""
            if self.detail:
                if not self.detail_key(scr, ch):
                    return
                continue
            rs = self.rows()
            if pending:
                k, pending = pending, ""
                if k == "g":
                    if ch == "g":
                        self.cur = 0
                    for v, _, key in self.model.views():
                        if ch == key:
                            self.go(v)
                elif k == "c" and self.view == "next":
                    keys = {v: kk for kk, v in context_keys(self.model.me.get("contexts") or []).items()}
                    if ch == "a":
                        self.ctx = ""
                    elif ch in keys:
                        self.ctx, self.cur = keys[ch], 0
                continue
            listing = self.view == "projects" and not self.project  # rows are projects, not tasks
            lists = self.view == "lists" and not self.list_id  # rows are lists
            if (self.project or self.list_id) and ch in ("\x1b", "\x7f", "\b", curses.KEY_BACKSPACE):
                self.back()
            elif ch in ("q", "\x1b"):
                return
            elif ch in ("\n", "\r", curses.KEY_ENTER):
                if listing and rs:
                    self.open_project(rs[self.cur]["id"])
                elif lists and rs:
                    self.open_list(rs[self.cur]["id"])
                elif rs:
                    self.detail, self.scroll = rs[self.cur]["id"], 0
            elif ch == "A":
                self.cycle_area()
            elif isinstance(ch, str) and ch in "123456789":
                vs = [v for v, _, _ in self.model.views()]
                if int(ch) <= len(vs):
                    self.go(vs[int(ch) - 1])
            elif ch in ("g", "c"):
                pending = ch
            elif ch in ("j", curses.KEY_DOWN):
                self.cur = min(self.cur + 1, len(rs) - 1)
            elif ch in ("k", curses.KEY_UP):
                self.cur = max(self.cur - 1, 0)
            elif ch == "G":
                self.cur = len(rs) - 1
            elif ch in ("l", "\t", curses.KEY_RIGHT, "h", curses.KEY_LEFT, curses.KEY_BTAB):
                vs = [v for v, _, _ in self.model.views()]
                n = vs.index(self.view) if self.view in vs else 0
                d = -1 if ch in ("h", curses.KEY_LEFT, curses.KEY_BTAB) else 1
                self.go(vs[(n + d) % len(vs)])
            elif ch in ("x", " ") and rs and not listing and not lists:  # never tick a whole project from the list
                self.done(rs[self.cur])
            elif ch == "e" and rs and not lists:
                self.edit_text(scr, rs[self.cur], listing)
            elif ch == "o" and rs and not lists:
                self.goto_project(rs[self.cur])
            elif ch == "d" and rs and not listing and not lists and not self.model.shopping(rs[self.cur]):
                self.edit_due(scr, rs[self.cur])
            elif ch == "m" and rs and not listing and not lists:
                self.move(scr, rs[self.cur])
            elif ch == "s" and rs and self.list_id and self.model.shopping(rs[self.cur]):
                self.set_store(scr, rs[self.cur], advance=True)
            elif ch == "a":
                self.add(scr)
            elif ch == "r":
                self.msg = "Refreshing…"
                self.refresh()
            elif ch == "?":
                self.help, self.msg = True, ""


def login(server: str) -> None:
    import getpass  # imported here: keeps startup fast (see test_startup)

    user = input(f"Sign in to {server}\nusername [{store.last_username()}]: ").strip() or store.last_username()
    pw = getpass.getpass("password: ")
    try:
        r = call(server, None, "POST", "/api/login", {"username": user, "password": pw, "device": "jd"})
    except Failed as e:
        sys.exit(f"jd: {e}")
    store.save_token(r["token"], user)
    print("Signed in.")


def bar_status(server: str, token: str | None) -> None:
    """Print the bar icon and counts as Waybar JSON (custom module, `return-type: json`)."""
    data = None
    if token:
        try:
            data = download(server, token)
        except Failed:
            pass
    data = data or load_cache()
    if data is None:
        print(json.dumps({"text": "", "tooltip": "jd: not signed in", "class": "off"}))
        return
    m = Model(data)
    n = {v: len(m.view(v)) for v, _, _ in VIEWS}
    tip = "  ".join(f"{name} {n[v]}" for v, name, _ in m.views() if v != "lists")
    if not m.me.get("today_on") and n["today"]:
        tip += f"\nDue {n['today']}"
    # the icon only; the colour says whether something is due or waits in the Inbox
    cls = "due" if n["today"] else "inbox" if n["inbox"] else "clear"
    print(json.dumps({"text": ICON, "tooltip": tip, "class": cls}))


def bench() -> None:
    """`jd --bench`: where the start time goes, in ms."""
    import subprocess  # imported here: keeps startup fast (see test_startup)

    def timed(label: str, fn):
        t = time.perf_counter()
        out = fn()
        print(f"{label:<28}{(time.perf_counter() - t) * 1000:7.1f} ms")
        return out

    timed("python + import (new run)", lambda: subprocess.run([sys.executable, "-c", "import justdo.tasks"], check=True))
    m = timed("cache load + model", lambda: Model(load_cache() or {}))
    timed(f"all views ({len(m.items)} items)", lambda: [m.view(v) for v, _, _ in VIEWS])


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--bench"]:
        return bench()
    server = store.resolve_server(None)
    if not server:
        sys.exit("jd: no server address. Create it once:\n\n"
                 f"    mkdir -p {store.config_dir()} && printf 'server = \"https://HOST:8443\"\\n' > {store.config_path()}")
    if argv[:1] == ["login"]:
        return login(server)
    token = store.load_token()
    if argv[:1] == ["--bar"]:
        return bar_status(server, token)
    if not token:
        sys.exit("jd: not signed in. Run:  jd login")
    if argv[:1] == ["--notify"]:
        from . import notify  # imported here: keeps startup fast (see test_startup)

        return notify.main(server, argv[1:])
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(App(server, token).run)
    import subprocess  # imported here: keeps startup fast (see test_startup)

    # ask the bar module (signal 20) to read the new count
    subprocess.run(["pkill", "-RTMIN+20", "-x", "waybar"], stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
