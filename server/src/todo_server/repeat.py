"""Repeating tasks: rule validation and the next occurrence.

Rule: ``<unit>:<n>[:<extra>]`` with n in 1..365.
  d:N, w:N, w:N:mo,th, m:N, m:N:DD, y:N
"""

import calendar
import os
import re
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

WEEKDAYS = ["mo", "tu", "we", "th", "fr", "sa", "su"]
_RULE = re.compile(r"^(?:([dy]):(\d{1,3})|w:(\d{1,3})(?::([a-z]{2}(?:,[a-z]{2})*))?|m:(\d{1,3})(?::(\d{1,2}))?)$")


def _system_zone() -> ZoneInfo:
    """The machine's zone: TZ, else the /etc/localtime link, else UTC."""
    name = os.environ.get("TZ", "").lstrip(":")
    if not name:
        try:
            link = os.path.realpath("/etc/localtime")
            name = link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else ""
        except OSError:
            name = ""
    try:
        return ZoneInfo(name or "UTC")
    except (KeyError, ValueError, OSError):
        return ZoneInfo("UTC")


def tz() -> ZoneInfo:
    """The zone for "today" and reminders: TODO_TZ, else the machine's zone."""
    name = os.environ.get("TODO_TZ")
    return ZoneInfo(name) if name else _system_zone()


def parse(rule) -> tuple[str, int, object]:
    """Return (unit, n, extra); extra is a sorted weekday-index list, a day number or None. ValueError if invalid."""
    if not isinstance(rule, str):
        raise ValueError("repeat must be a string")
    m = _RULE.match(rule)
    if not m:
        raise ValueError("invalid repeat rule")
    if m.group(1):
        unit, n, extra = m.group(1), int(m.group(2)), None
    elif rule.startswith("w"):
        unit, n, extra = "w", int(m.group(3)), None
        if m.group(4):
            days = m.group(4).split(",")
            if any(d not in WEEKDAYS for d in days):
                raise ValueError("invalid weekday")
            extra = sorted({WEEKDAYS.index(d) for d in days})
    else:
        unit, n, extra = "m", int(m.group(5)), None
        if m.group(6) is not None:
            extra = int(m.group(6))
            if not 1 <= extra <= 31:
                raise ValueError("invalid day of month")
    if not 1 <= n <= 365:
        raise ValueError("n must be 1..365")
    return unit, n, extra


def validate(rule) -> str:
    """Return the rule unchanged if valid, else raise ValueError."""
    parse(rule)
    return rule


def _add_months(year: int, month: int, k: int, day: int) -> date:
    y, mo = divmod(year * 12 + (month - 1) + k, 12)
    mo += 1
    return date(y, mo, min(day, calendar.monthrange(y, mo)[1]))


def _next_date(unit: str, n: int, extra, base: date, today: date) -> date:
    if unit == "d" or (unit == "w" and extra is None):
        step = n * (7 if unit == "w" else 1)
        k = max((today - base).days // step, 0) + 1
        return base + timedelta(days=k * step)
    if unit == "w":
        monday = base - timedelta(days=base.weekday())
        d = max(base, today) + timedelta(days=1)
        while True:
            wk = (d - timedelta(days=d.weekday()) - monday).days // 7
            if d.weekday() in extra and wk % n == 0:
                return d
            d += timedelta(days=1)
    if unit == "m":
        day = extra if extra is not None else base.day
        k = 1
        while True:
            c = _add_months(base.year, base.month, k * n, day)
            if c > today:
                return c
            k += 1
    k = 1
    while True:
        y = base.year + k * n
        feb29 = (base.month, base.day) == (2, 29) and not calendar.isleap(y)
        c = date(y, base.month, 28 if feb29 else base.day)
        if c > today:
            return c
        k += 1


def next_occurrence(rule: str, due: str | None, remind_at: str | None, today: date | None = None):
    """Return (new_due, new_remind_at) for the next occurrence after today."""
    unit, n, extra = parse(rule)
    zone = tz()
    if today is None:
        today = datetime.now(zone).date()
    local_remind = None
    if remind_at:
        local_remind = datetime.fromisoformat(remind_at).astimezone(zone)
    if due:
        base = date.fromisoformat(due)
    elif local_remind:
        base = local_remind.date()
    else:
        base = today
    new_due = _next_date(unit, n, extra, base, today)
    new_remind = None
    if local_remind:
        wall = datetime.combine(new_due, local_remind.time(), tzinfo=zone)
        new_remind = wall.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return new_due.isoformat(), new_remind
