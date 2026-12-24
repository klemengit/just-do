"""`jd`: a small, fast terminal view of the todo tasks: Inbox, Today and Next.

Standard library only, so it starts at once. It shows the last downloaded data first and refreshes in the
background. Ticking and adding go straight to the server. Settings and token are shared with `just-do`
(~/.config/just-do/); `jd login` signs in.
"""

from __future__ import annotations

import curses
import getpass
import json
import locale
import os
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from datetime import date
from pathlib import Path

from . import store

VIEWS = [("inbox", "Inbox", "i"), ("today", "Today", "t"), ("next", "Next", "n")]
# colour pairs: set up in App.run; 0 (no colour) where the terminal has none
ACCENT, PROJECT, LATE, CONTEXT, WAITING, DUE = 1, 2, 3, 4, 5, 6


def col(n: int) -> int:
    return curses.color_pair(n) if curses.has_colors() else 0


HELP = "j/k move  x tick  a add  g i/n screen  c+letter context  r refresh  q quit"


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
        "me": {k: me.get(k) for k in ("id", "contexts", "tasks_id", "display_name", "today_on")},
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

    def view(self, name: str) -> list[dict]:
        order = lambda i: (i.get("position") or 0, i.get("created_at") or 0)  # noqa: E731
        if name == "inbox":
            ib = self.inbox_id()
            return sorted((i for i in self.items.values() if i.get("list_id") == ib and not i.get("parent_id")), key=order)
        if name == "today":
            today = date.today().isoformat()
            out = [i for i in self.items.values() if self.task_list(i) and self.state(i) != "later" and not self.hidden_by_parent(i)
                   and ((i.get("due") and i["due"][:10] <= today) or (self.state(i) == "waiting" and (i.get("state_date") or "9") <= today))]
            return sorted(out, key=lambda i: ((i.get("due") or i.get("state_date") or ""), *order(i)))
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


# ---- screen -------------------------------------------------------------------

class App:
    def __init__(self, server: str, token: str):
        self.server, self.token = server, token
        cached = load_cache()
        self.model = Model(cached or {})
        self.loaded = cached is not None
        self.view = "next"
        self.ctx = ""
        self.cur = 0
        self.msg = "" if cached else "Loading…"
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
                    self.msg = str(e)
            self.dirty = True
        threading.Thread(target=run, daemon=True).start()

    def write(self, fn, ok: str):
        def run():
            try:
                fn()
                self.msg = ok
            except Failed as e:
                self.msg = f"Not saved: {e}"
            self.dirty = True
            self.refresh()
        threading.Thread(target=run, daemon=True).start()

    def rows(self) -> list[dict]:
        rs = self.model.view(self.view)
        if self.view == "next" and self.ctx:
            rs = [i for i in rs if not i.get("context") or i["context"] == self.ctx]
        return rs

    def counts(self):
        return {v: len(self.model.view(v)) for v, _, _ in self.model.views()}

    # drawing
    def draw(self, scr):
        scr.erase()
        h, w = scr.getmaxyx()
        put = lambda y, x, s, a=0: scr.addnstr(y, x, s, max(0, w - x - 1), a) if 0 <= y < h and x < w - 1 else None  # noqa: E731
        x = 1
        cn = self.counts()
        for v, name, key in self.model.views():
            label = f" {name} {cn[v]} "
            put(0, x, label, (curses.A_REVERSE | col(ACCENT) if v == self.view else 0) | curses.A_BOLD)
            x += len(label)
            put(0, x, f"g{key} ", curses.A_DIM)
            x += 4
        y = 1
        ctxs = self.model.me.get("contexts") or []
        if self.view == "next" and ctxs:
            keys = context_keys(ctxs)
            x = 1
            for k, name in [("", "All"), *[(c["key"], c["name"]) for c in ctxs]]:
                lbl = f" {name} "
                put(1, x, lbl, curses.A_REVERSE | curses.A_BOLD | col(CONTEXT) if k == self.ctx else col(CONTEXT))
                x += len(lbl)
                letter = "a" if not k else keys.get(k)
                if letter:
                    put(1, x, f"c{letter} ", curses.A_DIM)
                    x += 4
            y = 2
        rs = self.rows()
        self.cur = max(0, min(self.cur, len(rs) - 1))
        top = y + 1
        room = h - top - 1
        start = max(0, self.cur - room + 1)
        if not rs and self.loaded:
            put(top, 2, "Nothing here.", curses.A_DIM)
        names = {c["key"]: c["name"] for c in ctxs}
        today = date.today().isoformat()
        for n, i in enumerate(rs[start:start + room]):
            sel = start + n == self.cur
            p = self.model.parent(i)
            line = ("› " if sel else "  ")
            yy = top + n
            put(yy, 1, line, curses.A_BOLD | col(ACCENT) if sel else 0)
            xx = 3
            if p:
                pn = (p.get("name") or p.get("text") or "") + " › "
                put(yy, xx, pn, col(PROJECT))
                xx += len(pn)
            put(yy, xx, i.get("text") or "", curses.A_BOLD if sel else 0)
            xx += len(i.get("text") or "") + 2
            extra = []
            if i.get("due"):
                late = i["due"][:10] < today
                extra.append((("late " if late else "") + i["due"][:10], col(LATE if late else DUE)))
            if self.model.state(i) == "waiting":
                extra.append(("waiting" + (f" {i['waiting_for']}" if i.get("waiting_for") else ""), col(WAITING)))
            if names.get(i.get("context")):
                extra.append(("@" + names[i["context"]], col(CONTEXT)))
            for t, a in extra:
                put(yy, xx, t, a)
                xx += len(t) + 2
        put(h - 1, 1, self.msg or HELP, curses.A_DIM)
        scr.refresh()

    def prompt(self, scr, label: str) -> str:
        h, w = scr.getmaxyx()
        curses.curs_set(1)
        text = ""
        while True:
            scr.move(h - 1, 0)
            scr.clrtoeol()
            scr.addnstr(h - 1, 1, label + text, w - 2)
            scr.refresh()
            try:
                ch = scr.get_wch()
            except curses.error:  # the 150 ms key timeout of the main loop
                continue
            if ch in ("\n", "\r"):
                break
            if ch == "\x1b":
                text = ""
                break
            if ch in ("\x7f", "\b", curses.KEY_BACKSPACE):
                text = text[:-1]
            elif isinstance(ch, str) and ch.isprintable():
                text += ch
        curses.curs_set(0)
        return text.strip()

    def run(self, scr):
        curses.curs_set(0)
        if curses.has_colors():
            curses.use_default_colors()
            for n, c in ((ACCENT, curses.COLOR_CYAN), (PROJECT, curses.COLOR_BLUE), (LATE, curses.COLOR_RED),
                         (CONTEXT, curses.COLOR_GREEN), (WAITING, curses.COLOR_MAGENTA), (DUE, curses.COLOR_YELLOW)):
                curses.init_pair(n, c, -1)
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
            rs = self.rows()
            if pending:
                k, pending = pending, ""
                if k == "g":
                    if ch == "g":
                        self.cur = 0
                    for v, _, key in self.model.views():
                        if ch == key:
                            self.view, self.cur = v, 0
                elif k == "c" and self.view == "next":
                    keys = {v: kk for kk, v in context_keys(self.model.me.get("contexts") or []).items()}
                    if ch == "a":
                        self.ctx = ""
                    elif ch in keys:
                        self.ctx, self.cur = keys[ch], 0
                continue
            if ch in ("q", "\x1b"):
                return
            if ch in ("g", "c"):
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
                self.view, self.cur = vs[(n + d) % len(vs)], 0
            elif ch in ("x", " ") and rs:
                i = rs[self.cur]
                with self.lock:
                    if not i.get("repeat"):
                        self.model.items.pop(i["id"], None)
                self.write(lambda i=i: call(self.server, self.token, "PATCH", f"/api/items/{i['id']}", {"done": True}),
                           f"Done: {i.get('text')}")
            elif ch == "a":
                text = self.prompt(scr, "Add to Inbox: ")
                ib = self.model.inbox_id()
                if text and ib:
                    body = {"id": str(uuid.uuid4()), "list_id": ib, "text": text, "ts": int(time.time() * 1000)}
                    with self.lock:
                        self.model.items[body["id"]] = {**body, "position": body["ts"], "created_at": body["ts"]}
                    self.write(lambda: call(self.server, self.token, "POST", "/api/items", body), f"Added: {text}")
            elif ch == "r":
                self.msg = "Refreshing…"
                self.refresh()
            elif ch == "?":
                self.msg = HELP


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
    """Print the Today count as Waybar JSON (custom module, `return-type: json`)."""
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
    # the number: Today when that screen is on, else the Inbox; yellow while something is due
    shown = n["today"] if m.me.get("today_on") else n["inbox"]
    tip = "  ".join(f"{name} {n[v]}" for v, name, _ in m.views())
    if not m.me.get("today_on") and n["today"]:
        tip += f"\nDue {n['today']}"
    print(json.dumps({"text": f"\u2713 {shown}" if shown else "\u2713", "tooltip": tip,
                      "class": "due" if n["today"] else "clear"}))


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
