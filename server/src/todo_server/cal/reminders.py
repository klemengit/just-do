"""Event reminders: per-user settings, finding due occurrences and the push loop.

Reuses the todo app's push system (`push_subs`, VAPID, `push.notify_user`). One push per
(user, event, occurrence start); `cal_reminders_sent` makes restarts safe.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import logging
import os
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .. import db, mailer, push, repeat as repeat_mod

log = logging.getLogger("todo.cal.reminders")

DEFAULTS = {"enabled": True, "lead_min": 10, "all_day_min": 9 * 60, "push": True, "email": False}
_warned_smtp = False
MAX_LEAD_MIN = 7 * 1440
START_GRACE = timedelta(minutes=5)  # a timed reminder still goes out this long after the start
ALL_DAY_GRACE = timedelta(hours=3)  # an all-day reminder is dropped this long after its time
SNOOZE_MAX_MIN = 24 * 60
SNOOZE_AFTER_END = timedelta(hours=1)  # a snoozed reminder is dropped this long after the event ends
SENT_KEEP_MS = 3 * 24 * 3600 * 1000


def interval_sec() -> float:
    """Seconds between runs of the loop; 0 turns it off."""
    try:
        return float(os.environ.get("CAL_REMIND_SEC") or 30)
    except ValueError:
        return 30.0


# --- settings -------------------------------------------------------------------


def get_settings(conn: sqlite3.Connection, user_id: int) -> dict:
    row = conn.execute("SELECT * FROM cal_reminder_settings WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        return dict(DEFAULTS)
    return {"enabled": bool(row["enabled"]), "lead_min": row["lead_min"], "all_day_min": row["all_day_min"],
            "push": bool(row["push"]), "email": bool(row["email"])}


def set_settings(conn: sqlite3.Connection, user_id: int, changes: dict) -> dict:
    cur = {**get_settings(conn, user_id), **changes}
    with db.tx(conn):
        conn.execute(
            """INSERT INTO cal_reminder_settings (user_id, enabled, lead_min, all_day_min, push, email) VALUES (?,?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET enabled = excluded.enabled, lead_min = excluded.lead_min,
               all_day_min = excluded.all_day_min, push = excluded.push, email = excluded.email""",
            (user_id, int(cur["enabled"]), cur["lead_min"], cur["all_day_min"], int(cur["push"]), int(cur["email"])),
        )
    return cur


# --- occurrences ----------------------------------------------------------------


def _zone(name: str | None, fallback: ZoneInfo) -> ZoneInfo:
    try:
        return ZoneInfo(name) if name else fallback
    except Exception:  # noqa: BLE001 - unknown zone name
        return fallback


def is_occurrence(rule: str, base: date, d: date) -> bool:
    """True when date `d` is an occurrence of repeat `rule` that starts on `base` (same rules as web/calendar/expand.js)."""
    if d == base:
        return True
    if d < base:
        return False
    unit, n, extra = repeat_mod.parse(rule)
    days = (d - base).days
    if unit == "d":
        return days % n == 0
    if unit == "w":
        if extra is None:
            return days % (7 * n) == 0
        weeks = ((d - timedelta(days=d.weekday())) - (base - timedelta(days=base.weekday()))).days // 7
        return d.weekday() in extra and weeks % n == 0
    months = n if unit == "m" else 12 * n
    if ((d.year * 12 + d.month) - (base.year * 12 + base.month)) % months:
        return False
    day = extra if unit == "m" and extra else base.day
    return d.day == min(day, calendar.monthrange(d.year, d.month)[1])


def occurrences(ev: sqlite3.Row, lo: datetime, hi: datetime, default_tz: ZoneInfo):
    """Occurrences of an event whose start lies in [lo, hi]: (key, start, all_day, tz).

    `start` is an aware datetime; for all-day events it is local midnight of the day. `key` is
    the stored start of the occurrence ("YYYY-MM-DD" or UTC "…Z"), the dedupe key.
    """
    zone = _zone(ev["tz"], default_tz)
    all_day = bool(ev["all_day"])
    rule = ev["repeat"]
    if all_day:
        base = date.fromisoformat(ev["dt_start"])
        wall = (0, 0, 0)
    else:
        s0 = datetime.strptime(ev["dt_start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).astimezone(zone)
        base, wall = s0.date(), (s0.hour, s0.minute, s0.second)
    if rule:
        until = date.fromisoformat(ev["repeat_until"]) if ev["repeat_until"] else None
        ex = set(json.loads(ev["exdates"])) if ev["exdates"] else set()
        d = lo.astimezone(zone).date() - timedelta(days=1)
        last = hi.astimezone(zone).date() + timedelta(days=1)
        days = []
        while d <= last:
            if is_occurrence(rule, base, d) and d.isoformat() not in ex and (until is None or d <= until):
                days.append(d)
            d += timedelta(days=1)
    else:
        days = [base]
    for d in days:
        start = datetime(d.year, d.month, d.day, *wall, tzinfo=zone)
        if not lo <= start <= hi:
            continue
        key = d.isoformat() if all_day else start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        yield key, start, all_day, zone


def lead_for(ev: sqlite3.Row, settings: dict, all_day: bool = False) -> int | None:
    """Minutes before the start, or None for no reminder: the event's own value, else the user's default.

    The default lead does not apply to all-day events; they use the all-day time of day (lead 0).
    """
    r = ev["reminder"]
    if r is not None:
        return None if r < 0 else r
    return 0 if all_day else settings["lead_min"]


def channels(ev: sqlite3.Row, settings: dict) -> tuple[bool, bool]:
    """(push, email): the event's own channel choice, else the user's account settings."""
    via = ev["reminder_via"]
    if via is None:
        return settings["push"], settings["email"]
    return via in ("push", "both"), via in ("email", "both")


def fire_time(start: datetime, all_day: bool, lead: int, settings: dict) -> datetime:
    """When the reminder goes out.

    Timed: `lead` minutes before the start. All-day: at the user's time of day on the day of
    the event, moved back by the event's own lead (the default lead does not apply to all-day events).
    """
    if not all_day:
        return start - timedelta(minutes=lead)
    naive = start.replace(tzinfo=None) + timedelta(minutes=settings["all_day_min"] - lead)
    return naive.replace(tzinfo=start.tzinfo)


def is_due(start: datetime, all_day: bool, fire: datetime, now: datetime) -> bool:
    if now < fire:
        return False
    return now < fire + ALL_DAY_GRACE if all_day else now <= start + START_GRACE


def _clock(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def message(ev: sqlite3.Row, start: datetime, all_day: bool, now: datetime, zone: ZoneInfo) -> tuple[str, str]:
    """Title and body of the notification."""
    parts = []
    today = now.astimezone(zone).date()
    d = start.date()
    day = "Today" if d == today else "Tomorrow" if d == today + timedelta(days=1) else f"{d:%a} {d.day} {d:%b}"
    if all_day:
        parts.append(f"{day}, all day")
    else:
        mins = round((start - now).total_seconds() / 60)
        end = datetime.strptime(ev["dt_end"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).astimezone(zone)
        span = _clock(start) + (f"–{_clock(end)}" if end > start else "")
        if d != today:
            parts.append(f"{day}, {span}")
        else:
            parts += ["Now" if mins <= 0 else f"In {mins} min", span]
    if ev["location"]:
        parts.append(ev["location"])
    return ev["title"] or "(no title)", " · ".join(parts)


# --- the run ----------------------------------------------------------------------


def run_once(db_path: Path, vapid, now: datetime | None = None) -> int:
    """Send every reminder that is due. Returns the number of (user, event, occurrence) reminders sent."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    zone = repeat_mod.tz()
    lo = now - timedelta(days=1)
    hi = now + timedelta(minutes=MAX_LEAD_MIN) + timedelta(days=1)
    conn = db.connect(db_path)
    try:
        events = conn.execute(
            """SELECT e.* FROM events e JOIN calendars c ON c.id = e.calendar_id
               WHERE e.deleted = 0 AND c.deleted = 0 AND (
                 (e.repeat IS NOT NULL AND e.dt_start <= ?) OR (e.repeat IS NULL AND e.dt_start BETWEEN ? AND ?))""",
            ((hi + timedelta(days=1)).strftime("%Y-%m-%d"), (lo - timedelta(days=1)).strftime("%Y-%m-%d"),
             (hi + timedelta(days=1)).strftime("%Y-%m-%d")),
        ).fetchall()
        # An occurrence of a local series that has its own row (an edit of that one occurrence) is
        # reminded through that row, not the series.
        overridden = {(r[0], r[1]) for r in conn.execute(
            "SELECT series_id, occurrence_start FROM events WHERE deleted = 0 AND series_id IS NOT NULL "
            "AND occurrence_start IS NOT NULL")}
        recipients: dict[str, list] = {}
        sent = 0
        for ev in events:
            try:
                if ev["calendar_id"] not in recipients:
                    recipients[ev["calendar_id"]] = _recipients(conn, ev["calendar_id"])
                users = recipients[ev["calendar_id"]]
                if not users:
                    continue
                for key, start, all_day, ezone in occurrences(ev, lo, hi, zone):
                    if ev["repeat"] and (ev["id"], key) in overridden:
                        continue
                    for uid, settings, has_sub, addr in users:
                        lead = lead_for(ev, settings, all_day)
                        if lead is None:
                            continue
                        use_push, use_email = channels(ev, settings)
                        if not ((use_push and has_sub) or (use_email and addr)):
                            continue
                        fire = fire_time(start, all_day, lead, settings)
                        if not is_due(start, all_day, fire, now):
                            continue
                        with db.tx(conn):
                            new = conn.execute(
                                "INSERT OR IGNORE INTO cal_reminders_sent (user_id, event_id, occ, sent_at) VALUES (?,?,?,?)",
                                (uid, ev["id"], key, db.now_ms()),
                            ).rowcount
                        if not new:
                            continue
                        title, body = message(ev, start, all_day, now, ezone)
                        payload = {
                            "title": title, "body": body, "tag": f"cal:{ev['id']}:{key}", "cal_event": ev["id"], "cal_occ": key,
                            "url": f"/calendar/#event={_q(ev['id'])}&date={start.date().isoformat()}",
                        }
                        if use_push and has_sub:
                            push.notify_user(db_path, vapid, uid, payload, "calendar")
                        if use_email and addr:
                            cal_name = conn.execute("SELECT name FROM calendars WHERE id = ?", (ev["calendar_id"],)).fetchone()[0]
                            send_email(addr, ev, start, all_day, ezone, cal_name, payload["url"])
                        sent += 1
            except Exception:  # noqa: BLE001 - one bad event must not stop everybody's reminders
                log.warning("calendar reminder skipped for event %s", ev["id"], exc_info=True)

        sent += _fire_snoozed(conn, db_path, vapid, now, zone)
        with db.tx(conn):
            conn.execute("DELETE FROM cal_reminders_sent WHERE sent_at < ?", (db.now_ms() - SENT_KEEP_MS,))
        return sent
    finally:
        conn.close()


def snooze(conn: sqlite3.Connection, user_id: int, event_id: str, occ: str, minutes: int) -> bool:
    """Send the reminder of one occurrence again in `minutes`. False when it was never sent to this user."""
    ev = conn.execute("SELECT calendar_id FROM events WHERE id = ?", (event_id,)).fetchone()
    if ev is None or not _is_member(conn, ev["calendar_id"], user_id):
        return False
    with db.tx(conn):
        return bool(conn.execute(
            "UPDATE cal_reminders_sent SET snooze_until = ? WHERE user_id = ? AND event_id = ? AND occ = ?",
            (db.now_ms() + minutes * 60_000, user_id, event_id, occ),
        ).rowcount)


def _fire_snoozed(conn: sqlite3.Connection, db_path: Path, vapid, now: datetime, zone: ZoneInfo) -> int:
    """Push again every snoozed reminder whose time has come, once. Past the event's end + 1 h it is dropped."""
    n = 0
    now_ms = int(now.timestamp() * 1000)
    for r in conn.execute(
        "SELECT user_id, event_id, occ FROM cal_reminders_sent WHERE snooze_until IS NOT NULL AND snooze_until <= ?",
        (now_ms,),
    ).fetchall():
        with db.tx(conn):  # clear first: a crash must not repeat it
            conn.execute("UPDATE cal_reminders_sent SET snooze_until = NULL WHERE user_id = ? AND event_id = ? AND occ = ?",
                         (r["user_id"], r["event_id"], r["occ"]))
        try:
            n += _fire_one_snoozed(conn, db_path, vapid, now, zone, r)
        except Exception:  # noqa: BLE001 - one bad row must not stop the others
            log.warning("snoozed reminder skipped for event %s", r["event_id"], exc_info=True)
    return n


def _fire_one_snoozed(conn, db_path, vapid, now, zone, r) -> int:
    ev = conn.execute("SELECT * FROM events WHERE id = ? AND deleted = 0", (r["event_id"],)).fetchone()
    if ev is None or not _is_member(conn, ev["calendar_id"], r["user_id"]):
        return 0  # gone, or the user has left the calendar since: the snoozed reminder dies
    ezone = _zone(ev["tz"], zone)
    all_day = bool(ev["all_day"])
    if all_day:
        start = datetime.fromisoformat(r["occ"]).replace(tzinfo=ezone)
        end = start + timedelta(days=1)
    else:
        start = datetime.strptime(r["occ"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).astimezone(ezone)
        length = datetime.strptime(ev["dt_end"], "%Y-%m-%dT%H:%M:%SZ") - datetime.strptime(ev["dt_start"], "%Y-%m-%dT%H:%M:%SZ")
        end = start + max(length, timedelta(0))
    if now > end + SNOOZE_AFTER_END:
        return 0
    title, body = message(ev, start, all_day, now, ezone)
    push.notify_user(db_path, vapid, r["user_id"], {
        "title": title, "body": body, "tag": f"cal:{ev['id']}:{r['occ']}", "cal_event": ev["id"], "cal_occ": r["occ"],
        "url": f"/calendar/#event={_q(ev['id'])}&date={start.date().isoformat()}",
    }, "calendar")
    return 1


def _is_member(conn: sqlite3.Connection, cal_id: str, user_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM cal_members m JOIN calendars c ON c.id = m.calendar_id "
        "WHERE m.calendar_id = ? AND m.user_id = ? AND c.deleted = 0", (cal_id, user_id)).fetchone() is not None


def send_email(addr: str, ev: sqlite3.Row, start: datetime, all_day: bool, zone: ZoneInfo, cal_name: str,
               path: str) -> bool:
    """Email one event reminder. Skipped (logged once) without SMTP; failures are logged only."""
    global _warned_smtp
    if not mailer.configured():
        if not _warned_smtp:
            log.warning("calendar email reminders skipped: TODO_SMTP_HOST is not set")
            _warned_smtp = True
        return False
    when = f"{start:%a %d %b}" if all_day else _clock(start)
    try:
        mailer.send(mailer.build_event_reminder(addr, ev["title"], when, all_day, cal_name, ev["location"], path))
    except Exception as e:  # noqa: BLE001
        log.warning("calendar email failed (%s): %s", addr, e)
        return False
    return True


def _q(s: str) -> str:
    return quote(s, safe="")


def _recipients(conn: sqlite3.Connection, cal_id: str) -> list[tuple[int, dict]]:
    """Members who want reminders from this calendar: (user id, settings, has push device, email or None)."""
    out = []
    for m in conn.execute(
        """SELECT m.user_id, u.email,
                  EXISTS (SELECT 1 FROM push_subs p WHERE p.user_id = m.user_id) AS has_sub
           FROM cal_members m JOIN users u ON u.id = m.user_id
           WHERE m.calendar_id = ? AND m.muted = 0""",
        (cal_id,),
    ).fetchall():
        s = get_settings(conn, m["user_id"])
        addr = m["email"] or None
        # Events can override push/email, so run_once picks the channels per event.
        if s["enabled"] and (m["has_sub"] or addr):
            out.append((m["user_id"], s, bool(m["has_sub"]), addr))
    return out


async def reminder_loop(db_path: Path, vapid) -> None:
    sec = interval_sec()
    if sec <= 0:
        return
    while True:
        try:
            await asyncio.to_thread(run_once, db_path, vapid)
        except Exception:  # noqa: BLE001
            log.exception("calendar reminder run failed")
        await asyncio.sleep(sec)
