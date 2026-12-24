"""`jd --notify`: reminders as desktop notifications.

The same items count as for the server's push reminders (server push.py): a reminder time that has come, not done,
not deleted, in a list of the user that is not deleted; any state, subtasks, shopping and shared lists included.
"""

from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from . import store, tasks

EVERY = 300  # seconds between downloads
NAP = 60  # the longest sleep, so that a laptop that was suspended catches up within a minute
MISSED = 15 * 60  # older than this at start: only counted
KEEP = 7 * 86400


def state_path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "just-do" / "notified.json"


def load_state() -> dict[tuple[str, str], float]:
    """(item id, remind_at) -> when it was notified."""
    try:
        return {(i, r): float(t) for i, r, t in json.loads(state_path().read_text())}
    except (OSError, ValueError, TypeError):
        return {}


def save_state(state: dict[tuple[str, str], float]) -> None:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump([[i, r, t] for (i, r), t in state.items()], f)
    os.replace(tmp, p)


def reminders(model: tasks.Model) -> list[tuple[float, dict]]:
    """(time, item) of every item with a reminder, earliest first."""
    out = []
    for i in model.items.values():
        if not i.get("remind_at") or i.get("done") or i.get("deleted") or i.get("list_id") not in model.lists:
            continue
        try:
            at = datetime.fromisoformat(i["remind_at"].replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        out.append((at, i))
    return sorted(out, key=lambda r: r[0])


def body(model: tasks.Model, i: dict) -> str:
    """"Project (or list) · due 25.12"."""
    p = model.parent(i)
    where = (p.get("name") or p.get("text")) if p else (model.lists.get(i.get("list_id")) or {}).get("name")
    due = ""
    if i.get("due"):
        y, m, d = i["due"][:10].split("-")
        due = f"due {int(d)}.{int(m)}"
    return " · ".join(x for x in (where, due) if x)


def check(model: tasks.Model, state: dict, now: float, starting: bool, notify) -> float | None:
    """Call `notify(summary, body)` for what is due and not yet notified, and record it in `state`.

    With `starting`, reminders older than MISSED are only counted, in one notification. Entries older than KEEP
    are dropped from `state` unless the item still has that reminder. Returns the time of the next reminder.
    """
    all_ = reminders(model)
    missed, upcoming = 0, None
    for at, i in all_:
        key = (i["id"], i["remind_at"])
        if at > now:
            upcoming = upcoming or at
        elif key not in state:
            if starting and now - at > MISSED:
                missed += 1
            else:
                notify(i.get("text") or "", body(model, i))
            state[key] = now
    if missed:
        notify(f"{missed} missed reminder{'' if missed == 1 else 's'}", "")
    current = {(i["id"], i["remind_at"]) for _, i in all_}
    for key in [k for k, t in state.items() if now - t > KEEP and k not in current]:
        del state[key]
    return upcoming


def cache_mtime() -> float:
    try:
        return tasks.cache_path().stat().st_mtime
    except OSError:
        return 0.0


def open_jd() -> None:
    cmd = ["jos-popup", "jd"] if shutil.which("jos-popup") else ["foot", "-e", "jd"]
    if shutil.which("systemd-run"):  # in its own scope, so that a restart of this service leaves the window open
        cmd = ["systemd-run", "--user", "--scope", "--collect", "--quiet", "--", *cmd]
    subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL)


def send(summary: str, text: str, wait: bool = True) -> None:
    """One notification. With `wait`, a click opens jd (mako runs the action named "default" on a left click)."""
    cmd = ["notify-send", "-a", "jd", "-u", "normal", *(["-A", "default=Open"] if wait else []),
           "--", summary, html.escape(text, quote=False)]  # the body is read as markup

    def run():
        try:
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode:
                print(f"jd: notify-send failed: {r.stderr.strip()}", file=sys.stderr, flush=True)
            elif r.stdout.strip() == "default":
                open_jd()
        except OSError as e:
            print(f"jd: {e}", file=sys.stderr, flush=True)

    if wait:
        threading.Thread(target=run, daemon=True).start()
    else:
        run()


def fetch(server: str) -> dict | None:
    """A fresh download, or None when the server cannot be used now; exits when signed out."""
    token = store.load_token()  # read each time: `jd login` may have replaced it
    if not token:
        sys.exit("jd: not signed in. Run:  jd login")
    try:
        return tasks.download(server, token)
    except tasks.SignedOut as e:
        sys.exit(f"jd: {e}")
    except (tasks.Failed, OSError, ValueError) as e:
        print(f"jd: {e}; using the last download", file=sys.stderr, flush=True)
        return None


def main(server: str, args: list[str]) -> None:
    if unknown := set(args) - {"--once", "--dry-run"}:
        sys.exit(f"jd: unknown option {' '.join(sorted(unknown))} (--notify [--once] [--dry-run])")
    once, dry = "--once" in args, "--dry-run" in args
    if not dry and not shutil.which("notify-send"):
        sys.exit("jd: notify-send is not installed (libnotify)")
    if dry:
        def notify(summary, text):
            print(f"{summary}  [{text}]" if text else summary, flush=True)
    else:
        def notify(summary, text):
            send(summary, text, wait=not once)  # waiting for a click would keep --once running
    state = load_state()
    data, starting, next_download = tasks.load_cache(), True, 0.0
    seen = cache_mtime()
    while True:
        fresh = None
        if time.time() >= next_download:
            fresh = fetch(server)
            data = fresh or data
            next_download = time.time() + EVERY
            seen = cache_mtime()
        elif (m := cache_mtime()) != seen:  # jd saved a newer download (it does after every change)
            seen, data = m, tasks.load_cache() or data
        now = time.time()
        before = dict(state)
        upcoming = check(tasks.Model(data or {}), state, now, starting, notify)
        if state != before and not dry:
            save_state(state)
        if fresh:
            starting = False  # offline at start, the first download is still part of the start
        if once:
            return
        time.sleep(max(1.0, min(NAP, next_download - now, (upcoming or now + NAP) - now)))
