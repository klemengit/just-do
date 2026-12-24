"""`jd`: a small, fast terminal view of the todo tasks: Inbox, Today, Next and Projects.

Standard library only, so it starts at once. It shows the last downloaded data first and refreshes in the
background. Today, Next and Projects can be
filtered by area (Work, Personal ...). Ticking, adding, editing text and due dates and moving a task go straight to the server. Settings and token are shared with `just-do`
(~/.config/just-do/); `jd login` signs in.
"""

from __future__ import annotations

import curses
import getpass
import json
import locale
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import date, timedelta
from pathlib import Path

from . import store

VIEWS = [("inbox", "Inbox", "i"), ("today", "Today", "t"), ("next", "Next", "n"), ("projects", "Projects", "p")]
DEFAULT_AREAS = [{"key": "work", "name": "Work"}, {"key": "personal", "name": "Personal"}]
ICON = "\U000f0752"
# the colours of the just-os `jos` apps (Tokyo Night, and Tokyo Night Day in the light theme)
PALETTES = {
    "dark": {"fg": "c0caf5", "muted": "565f89", "dim": "3b4261", "sel": "292e42", "blue": "7aa2f7",
             "green": "9ece6a", "yellow": "e0af68", "red": "f7768e", "magenta": "bb9af7"},
    "light": {"fg": "3760bf", "muted": "68709a", "dim": "8990b3", "sel": "c4c8da", "blue": "2e7de9",
              "green": "587539", "yellow": "8c6c3e", "red": "c64343", "magenta": "9854f1"},
}
LOOK: dict[tuple[str, bool], int] = {}  # (colour name, on the selected row) -> attribute; filled by setup_colours
KEYS = [("j k  ↓ ↑", "move"), ("gg  G", "first, last"), ("h l  ← →  Tab", "previous, next screen"),
        ("g+letter  1-9", "go to a screen"), ("gp", "on a step: open its project"), ("⏎", "open a project"),
        ("esc", "back, or quit"), ("x  Space", "done"), ("a", "add"), ("e", "edit text"), ("d", "due date"), ("m", "move"),
        ("A", "area"), ("c+letter", "context in Next (ca: all)"), ("r", "refresh"), ("?", "this list"), ("q", "quit")]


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


# ---- server ---------------------------------------------------------------

class Failed(Exception):
    pass


def call(server: str, token: str | None, method: str, path: str, body=None, timeout: float = 15):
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
            raise Failed("not signed in: run  jd login") from e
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
    data = {
        "me": {k: me.get(k) for k in ("id", "contexts", "tasks_id", "display_name", "today_on", "areas")} | {"inbox_id": s.get("inbox_id")},
        "lists": [l for l in s.get("lists", []) if not l.get("deleted") and l["id"] in keep],
        "items": [i for i in s.get("items", []) if not i.get("deleted") and not i.get("done")],
    }
    p = cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p.with_suffix(".tmp"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(p.with_suffix(".tmp"), p)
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

    @staticmethod
    def state(i) -> str:
        return i.get("state") or "normal"

    def hidden_by_parent(self, i) -> bool:
        p = self.parent(i)
        return bool(p) and self.state(p) == "later"

    def is_project(self, i) -> bool:
        l = self.lists.get(i.get("list_id"))
        own = bool(l) and (l["id"] == self.me.get("tasks_id") or l["id"] == self.inbox_id())
        return self.task_list(i) and not self.parent(i) and own and (i.get("kind") == "project" or bool(self.kids(i["id"])))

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
        """The items of a screen; `area` filters every screen but the Inbox ('' or a removed area is All)."""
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
        if name == "projects":
            return sorted((i for i in self.items.values() if self.state(i) != "later" and not i.get("done") and self.is_project(i)), key=order)
        # next: the next actions of To do projects, then single To do tasks of the Tasks list
        todo = lambda k: self.state(k) == "normal"  # noqa: E731
        out = []
        for p in sorted((i for i in self.items.values() if self.state(i) == "normal" and self.is_project(i)), key=order):
            steps = [k for k in self.kids(p["id"]) if todo(k)]
            out += steps if p.get("parallel") else steps[:1]
        tid = self.me.get("tasks_id")
        out += sorted((i for i in self.items.values() if i.get("list_id") == tid and todo(i) and not self.parent(i)
                       and not self.is_project(i) and i.get("kind") != "reference"), key=order)
        return out

    # moving a task (the same targets and fields as the app's "Move to project" and "Move to" sheets)
    def move_targets(self, i, area: str = "") -> list[tuple[str, str, str]]:
        """(kind, id, name) for the move picker: open projects, "No project", the user's own task lists."""
        out = []
        parent = self.parent(i)
        plain = self.task_list(i) and not self.is_project(i) and not self.kids(i["id"]) and i.get("kind") != "reference"
        if plain:  # a project or a task with subtasks cannot become a step
            out += [("project", p["id"], p.get("name") or p.get("text") or "") for p in self.view("projects", area)
                    if p["id"] != i["id"] and not (parent and p["id"] == parent["id"])]
        if parent:
            out.append(("none", "", "No project"))
        out += [("list", l["id"], l.get("name") or "") for l in sorted(self.lists.values(), key=lambda l: l.get("position") or 0)
                if l.get("kind") == "tasks" and (self.own(l) or l["id"] == self.inbox_id())  # the Inbox may be shared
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
        self.cur = 0
        self.msg = "" if cached else "Loading…"
        self.help = False  # the full key list is shown
        self.lock = threading.Lock()
        self.dirty = True

    # background work
    def refresh(self):
        def run():
            try:
                data = download(self.server, self.token)
                with self.lock:
                    self.model, self.loaded, self.msg = Model(data), True, ""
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
        rs = self.model.view(self.view, self.area)
        if self.view == "next" and self.ctx:
            rs = [i for i in rs if not i.get("context") or i["context"] == self.ctx]
        return rs

    def counts(self):
        return {v: len(self.model.view(v, self.area)) for v, _, _ in self.model.views()}

    def go(self, view: str):
        self.view, self.project, self.cur = view, None, 0

    def open_project(self, pid: str):
        self.view, self.project, self.cur = "projects", pid, 0

    def back(self):
        """From a project's steps to the list, with the cursor on that project."""
        pid, self.project = self.project, None
        self.cur = next((n for n, i in enumerate(self.rows()) if i["id"] == pid), 0)

    def cycle_area(self):
        keys = [a["key"] for a in self.model.areas()]
        if not keys:
            return
        ring = ["", *keys]
        now = self.area if self.area in ring else ""
        self.area = ring[(ring.index(now) + 1) % len(ring)]
        if not self.project:
            self.cur = 0
        save_area(self.area)

    # drawing
    def help_pairs(self) -> list[tuple[str, str]]:
        listing = self.view == "projects" and not self.project
        keys = [("⏎", "open"), ("e", "edit")] if listing else [("x", "done"), ("e", "edit"), ("d", "due"), ("m", "move")]
        back = [("esc", "back")] if self.project else []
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
        if self.project:
            pr = self.model.items[self.project]
            x = put(scr, top, 2, "─ ", look("dim"))
            x = put(scr, top, x, pr.get("name") or pr.get("text") or "", look("muted"))
            put(scr, top, x, " " + "─" * max(0, w - 3 - x), look("dim")) if x < w - 3 else None
            top += 1
        self.cur = max(0, min(self.cur, len(rs) - 1))
        room = max(1, h - 3 - top)  # a blank row, the help line and the bottom padding stay free
        start = max(0, self.cur - room + 1)
        if not rs and self.loaded:
            put(scr, top, 2, "Nothing here.", look("muted"))
        names = {c["key"]: c["name"] for c in ctxs}
        today = date.today().isoformat()
        for n, i in enumerate(rs[start:start + room]):
            sel = start + n == self.cur
            yy = top + n
            if sel:
                select_row(scr, yy)
            p = self.model.parent(i)
            text = look("fg", sel, bold=sel)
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
        if self.msg:
            put(scr, h - 2, 2, self.msg, look("red" if isinstance(self.msg, Err) else "fg"))
        else:
            x = 2
            for key, what in self.help_pairs():
                x = put(scr, h - 2, put(scr, h - 2, x, key, look("fg")) + 1, what, look("muted")) + 2
        scr.refresh()

    def prompt(self, scr, label: str, initial: str = "") -> str | None:
        """One-line editor on the help line; the stripped text, or None when cancelled with Esc."""
        curses.curs_set(1)
        text, pos, off = initial, len(initial), 0
        while True:
            h, w = scr.getmaxyx()
            room = max(1, w - 4 - len(label))
            off = max(min(off, pos), pos - room + 1)  # scroll so the cursor stays visible
            scr.move(h - 2, 0)
            scr.clrtoeol()
            x = put(scr, h - 2, 2, label, look("muted"))
            put(scr, h - 2, x, text[off:off + room], look("fg"))
            scr.move(h - 2, min(w - 1, x + pos - off))
            scr.refresh()
            try:
                ch = scr.get_wch()
            except curses.error:  # the 150 ms key timeout of the main loop
                continue
            if ch == curses.KEY_RESIZE:  # or the old prompt line stays where it was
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
            elif ch == curses.KEY_LEFT:
                pos = max(0, pos - 1)
            elif ch == curses.KEY_RIGHT:
                pos = min(len(text), pos + 1)
            elif ch in ("\x01", curses.KEY_HOME):
                pos = 0
            elif ch in ("\x05", curses.KEY_END):
                pos = len(text)
            elif isinstance(ch, str) and ch.isprintable():
                text, pos = text[:pos] + ch + text[pos:], pos + 1
        curses.curs_set(0)
        return None if text is None else text.strip()

    def patch(self, item_id: str, fields: dict, ok: str):
        """Show the change at once, then send it."""
        with self.lock:
            if item_id in self.model.items:
                self.model.items[item_id].update(fields)
        self.write(lambda: call(self.server, self.token, "PATCH", f"/api/items/{item_id}", fields), ok)

    def edit_text(self, scr, i: dict, listing: bool):
        key = "name" if listing and i.get("name") else "text"  # a project row shows its name
        old = i.get(key) or ""
        new = self.prompt(scr, "Edit: ", old)
        if new and new != old.strip():
            self.patch(i["id"], {key: new}, f"Saved: {new}")

    def edit_due(self, scr, i: dict):
        old = (i.get("due") or "")[:10]
        text = self.prompt(scr, "Due: ", old)
        if text is None:
            return
        due = parse_due(text, date.today()) if text else None
        if text and not due:
            self.msg = Err(f"Not a date: {text}")
        elif due != (old or None):
            self.patch(i["id"], {"due": due}, f"Due {due}: {i.get('text')}" if due else f"No due date: {i.get('text')}")

    def pick(self, scr, title: str, targets: list[tuple]) -> tuple | None:
        """A list over the rows, narrowed by typing; the chosen (kind, id, name), or None on Esc."""
        curses.curs_set(1)
        text, cur, choice = "", 0, None
        hints = {"project": "project", "list": "list"}
        while True:
            found = [t for t in targets if fold(text) in fold(t[2])]
            cur = max(0, min(cur, len(found) - 1))
            scr.erase()
            h, w = scr.getmaxyx()
            put(scr, 1, 2, title, look("fg", bold=True))
            room = max(1, h - 6)
            start = max(0, cur - room + 1)
            if not found:
                put(scr, 3, 2, "No match.", look("muted"))
            for n, (kind, _, name) in enumerate(found[start:start + room]):
                sel = start + n == cur
                if sel:
                    select_row(scr, 3 + n)
                x = put(scr, 3 + n, 2, name, look("fg", sel, bold=sel)) + 2
                put(scr, 3 + n, x, hints.get(kind, ""), look("muted", sel))
            x = put(scr, h - 2, 2, "Move to: ", look("muted"))
            shown = text[-max(1, w - x - 3):]
            put(scr, h - 2, x, shown, look("fg"))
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
            elif ch in (curses.KEY_DOWN, "\x0e"):  # Ctrl+N
                cur += 1
            elif ch in (curses.KEY_UP, "\x10"):  # Ctrl+P
                cur -= 1
            elif ch in ("\x7f", "\b", curses.KEY_BACKSPACE):
                text, cur = text[:-1], 0
            elif ch == "\x15":  # Ctrl+U
                text, cur = "", 0
            elif isinstance(ch, str) and ch.isprintable():
                text, cur = text + ch, 0
        curses.curs_set(0)
        return choice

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
        self.refresh()
        pending = ""
        while True:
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
            rs = self.rows()
            if pending:
                k, pending = pending, ""
                if k == "g":
                    if ch == "g":
                        self.cur = 0
                    p = self.model.parent(rs[self.cur]) if rs and 0 <= self.cur < len(rs) else None
                    if ch == "p" and p and self.model.is_project(p):
                        self.open_project(p["id"])
                        continue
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
            if self.project and ch in ("\x1b", "\x7f", "\b", curses.KEY_BACKSPACE):
                self.back()
            elif ch in ("q", "\x1b"):
                return
            elif ch in ("\n", "\r", curses.KEY_ENTER):
                if listing and rs:
                    self.open_project(rs[self.cur]["id"])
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
            elif ch in ("x", " ") and rs and not listing:  # never tick a whole project from the list
                i = rs[self.cur]
                with self.lock:
                    if not i.get("repeat"):
                        self.model.items.pop(i["id"], None)
                self.write(lambda i=i: call(self.server, self.token, "PATCH", f"/api/items/{i['id']}", {"done": True}),
                           f"Done: {i.get('text')}")
            elif ch == "e" and rs:
                self.edit_text(scr, rs[self.cur], listing)
            elif ch == "d" and rs and not listing:
                self.edit_due(scr, rs[self.cur])
            elif ch == "m" and rs and not listing:
                self.move(scr, rs[self.cur])
            elif ch == "a":
                pr = self.model.items.get(self.project or "")
                text = self.prompt(scr, "Add step: " if pr else "Add to Inbox: ")
                lid = pr["list_id"] if pr else self.model.inbox_id()
                if text and lid:
                    body = {"id": str(uuid.uuid4()), "list_id": lid, "text": text, "ts": int(time.time() * 1000)}
                    if pr:
                        body["parent_id"] = pr["id"]
                    with self.lock:
                        self.model.items[body["id"]] = {**body, "position": body["ts"], "created_at": body["ts"]}
                    self.write(lambda: call(self.server, self.token, "POST", "/api/items", body), f"Added: {text}")
            elif ch == "r":
                self.msg = "Refreshing…"
                self.refresh()
            elif ch == "?":
                self.help, self.msg = True, ""


def login(server: str) -> None:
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
    tip = "  ".join(f"{name} {n[v]}" for v, name, _ in m.views())
    if not m.me.get("today_on") and n["today"]:
        tip += f"\nDue {n['today']}"
    # the icon only; the colour says whether something is due or waits in the Inbox
    cls = "due" if n["today"] else "inbox" if n["inbox"] else "clear"
    print(json.dumps({"text": ICON, "tooltip": tip, "class": cls}))


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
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
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(App(server, token).run)
    # ask the bar module (signal 20) to read the new count
    subprocess.run(["pkill", "-RTMIN+20", "-x", "waybar"], stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
