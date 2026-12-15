"""Record of sign-in attempts and of probing on the public listener, for the admin app.

Events go to `signin_events` (newest 10 000 rows, 30 days). Per-day totals by route and kind
go to `signin_daily` and the public 404 counts to `public_404_daily`, 30 days each, so the
totals stay right even when a flood pushes old events out. No password or token is stored.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import Counter

from . import db

log = logging.getLogger("todo.public")

KINDS = ("fail", "locked", "pending", "approved", "rejected", "ok")
KEEP_DAYS = 30
MAX_EVENTS = 10_000
MAX_PATHS_PER_DAY = 200  # distinct 404 paths kept per day; the rest count under OTHER
OTHER = "(other)"
TOTAL = ""  # path value of the row that holds a day's total
USERNAME_MAX = 64
PATH_MAX = 100


def _clean(text: str | None, limit: int) -> str:
    return "".join(c for c in (text or "") if c.isprintable())[:limit]


def _day(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def _cutoff_day(now_ms: int) -> str:
    return _day(now_ms - (KEEP_DAYS - 1) * 86400 * 1000)


def prune(conn: sqlite3.Connection, now: int | None = None) -> None:
    now = db.now_ms() if now is None else now
    conn.execute("DELETE FROM signin_events WHERE at < ?", (now - KEEP_DAYS * 86400 * 1000,))
    conn.execute("DELETE FROM signin_events WHERE id <= (SELECT MAX(id) FROM signin_events) - ?", (MAX_EVENTS,))
    cut = _cutoff_day(now)
    conn.execute("DELETE FROM signin_daily WHERE day < ?", (cut,))
    conn.execute("DELETE FROM public_404_daily WHERE day < ?", (cut,))


def record(conn: sqlite3.Connection, route: str, username: str, ip: str | None, kind: str, now: int | None = None) -> None:
    """Store one sign-in event and log it. Never raises: a full disk must not break a login."""
    now = db.now_ms() if now is None else now
    name, ip = _clean(username, USERNAME_MAX), _clean(ip, 64) or None
    if kind == "fail":
        log.warning("sign-in failed: route=%s user=%r ip=%s", route, name, ip)
    else:
        log.info("sign-in %s: route=%s user=%r ip=%s", kind, route, name, ip)
    try:
        conn.execute("INSERT INTO signin_events (at, route, username, ip, kind) VALUES (?,?,?,?,?)",
                     (now, route, name, ip, kind))
        conn.execute(
            "INSERT INTO signin_daily (day, route, kind, n) VALUES (?,?,?,1) "
            "ON CONFLICT(day, route, kind) DO UPDATE SET n = n + 1", (_day(now), route, kind))
        prune(conn, now)
    except sqlite3.Error:
        log.exception("could not record sign-in event")


class NotFoundCounter:
    """Counts public 404s in memory and writes them out in batches (a scan sends many per second)."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.counts: Counter = Counter()
        self.lock = threading.Lock()

    def add(self, path: str, now: int | None = None) -> None:
        key = (_day(db.now_ms() if now is None else now), _clean(path, PATH_MAX))
        with self.lock:
            if len(self.counts) > 1000 and key not in self.counts:  # a flood of unique paths between two flushes
                key = (key[0], OTHER)
            self.counts[key] += 1

    def flush(self) -> None:
        with self.lock:
            counts, self.counts = self.counts, Counter()
        if not counts:
            return
        conn = db.connect(self.db_path)
        try:
            with db.tx(conn):
                known: dict[str, set] = {}
                for (day, path), n in sorted(counts.items()):
                    paths = known.get(day)
                    if paths is None:
                        paths = known[day] = {r[0] for r in conn.execute(
                            "SELECT path FROM public_404_daily WHERE day = ? AND path != ?", (day, TOTAL))}
                    if path not in paths and len(paths - {OTHER}) >= MAX_PATHS_PER_DAY:
                        path = OTHER
                    paths.add(path)
                    for p in {path, TOTAL}:
                        conn.execute(
                            "INSERT INTO public_404_daily (day, path, n) VALUES (?,?,?) "
                            "ON CONFLICT(day, path) DO UPDATE SET n = n + excluded.n", (day, p, n))
                prune(conn)
        except sqlite3.Error:
            log.exception("could not store 404 counts")
        finally:
            conn.close()


def report(conn: sqlite3.Connection, limit: int = 200, top: int = 10) -> dict:
    """Recent events (newest first) and per-day totals for the last 30 days."""
    now = db.now_ms()
    cut = _cutoff_day(now)
    events = [
        {"id": r["id"], "at": r["at"], "route": r["route"], "username": r["username"], "ip": r["ip"], "kind": r["kind"]}
        for r in conn.execute("SELECT * FROM signin_events ORDER BY id DESC LIMIT ?", (limit,))
    ]
    days = {}
    for i in range(KEEP_DAYS):
        d = _day(now - i * 86400 * 1000)
        days[d] = {"day": d, "tailnet": {}, "public": {}, "not_found": 0, "top_paths": []}
    for r in conn.execute("SELECT * FROM signin_daily WHERE day >= ?", (cut,)):
        if r["day"] in days and r["route"] in ("tailnet", "public"):
            days[r["day"]][r["route"]][r["kind"]] = r["n"]
    for r in conn.execute(
        "SELECT * FROM public_404_daily WHERE day >= ? ORDER BY n DESC, path", (cut,)
    ):
        d = days.get(r["day"])
        if d is None:
            continue
        if r["path"] == TOTAL:
            d["not_found"] = r["n"]
        elif len(d["top_paths"]) < top:
            d["top_paths"].append({"path": r["path"], "n": r["n"]})
    return {"events": events, "days": list(days.values())}
