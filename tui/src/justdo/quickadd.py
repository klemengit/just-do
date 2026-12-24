"""What the web app's add box reads out of a task's text: date and time, repeat and #tags.

A port of web/todo/dates.js (findDates), repeat.js (findRepeat, firstOccurrence, describe) and parse.js
(extractTags). Keep the rules the same as there. `@word` is read only for shopping
lists (`parse_shopping`), as in the web app; a task's context is set from its suggestion buttons.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

_DAY = "mon(?:day)?|tue(?:s|sday)?|wed(?:s|nesday)?|thu(?:r|rs|rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
_MONTH = ("jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t|tember)?|"
          "oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_DAYS = "mon tue wed thu fri sat sun".split()
_L = r"(?<![\w@#])"  # not inside a word, not a @store or #tag
_N = r"(?<![\w@#.:/])"  # same, and not part of a number like 1.5 or 10:30
_GAP = re.compile(r"[\s,]*(?:on|at|@)?[\s,]*", re.I | re.A)


def _dm(d: int, month: int, year: int, today: date) -> date | None:
    """Day and month (and optional year); without a year the next one that is not in the past."""
    try:
        r = date(year or today.year, month, d)
        return r.replace(year=r.year + 1) if not year and r < today else r
    except ValueError:
        return None


def _amb(hour: str) -> bool:
    """An hour without am/pm that can mean two times: no leading zero, 1 to 11."""
    return bool(re.fullmatch(r"[1-9]|1[01]", hour))


def _range(m, now):
    pre, h1s, m1s, a1, h2s, m2s, a2 = m.groups()
    h1, h2, mi1, mi2 = int(h1s), int(h2s), int(m1s or 0), int(m2s or 0)
    if mi1 > 59 or mi2 > 59:
        return None
    a1, a2 = a1 and a1.lower(), a2 and a2.lower()
    if a1 or a2:
        if not (1 <= h1 <= 12 and 1 <= h2 <= 12):
            return None
        to24 = lambda h, ap: h % 12 + (12 if ap == "p" else 0)  # noqa: E731
        flip = lambda a: "p" if a == "a" else "a"  # noqa: E731
        tries = [(a1, a2)] if a1 and a2 else [(a2, a2), (flip(a2), a2)] if a2 else [(a1, a1), (a1, flip(a1))]
        ok = next(((x, y) for x, y in tries if to24(h1, x) * 60 + mi1 < to24(h2, y) * 60 + mi2), None)
        if not ok:
            return None
        s = to24(h1, ok[0])
    else:
        if h1 > 23 or h2 > 23:
            return None
        s, e = h1, h2
        if _amb(h1s) and h1 <= 6 and _amb(h2s):  # 1 to 6 on the clock means the afternoon
            s, e = s + 12, e + 12
        if s * 60 + mi1 >= e * 60 + mi2:
            return None
    bare = not (a1 or a2) and m1s is None and m2s is None
    return {"h": s, "m": mi1, "ampm": bool(a1 or a2), "bare": bare, "prefixed": bool(pre)}


def _weekday(m, now):
    return now.date() + timedelta(days=(_DAYS.index(m[1][:3].lower()) - now.weekday()) % 7 or 7)


def _count(s: str) -> int:
    return int(s) if s[0].isdigit() else 1


def _rel(m, now):
    step = timedelta(hours=1) if m[2].lower().startswith("h") else timedelta(minutes=1)
    return (now + _count(m[1]) * step).replace(second=0, microsecond=0)


def _rule(pattern: str, kind: str, fn, flags: int = re.I):
    return re.compile(pattern, flags | re.A), kind, fn


# (regex, "date" | "time" | "rel", resolver(match, now)); an earlier rule wins over a later overlapping one
_RULES = [
    _rule(_L + r"(today|tonight|tomorrow|tmrw|tmr)(?!\w)", "date",
          lambda m, now: now.date() + timedelta(days=0 if m[1].lower() in ("today", "tonight") else 1)),
    # "tom" = tomorrow only in lower case, so "Call Tom" stays a name
    _rule(_L + r"tom(?!\w)", "date", lambda m, now: now.date() + timedelta(days=1), 0),
    _rule(_L + r"next\s+week(?!\w)", "date", lambda m, now: now.date() + timedelta(days=7 - now.weekday())),
    _rule(_L + rf"(?:next\s+)?({_DAY})(?!\w)", "date", _weekday),
    _rule(_L + r"in\s+(\d+|an?)\s+(day|week)s?(?!\w)", "date",
          lambda m, now: now.date() + timedelta(days=_count(m[1]) * (7 if m[2].lower() == "week" else 1))),
    _rule(_L + r"in\s+(\d+|an?)\s*(hours?|hrs?|h|minutes?|mins?)(?!\w)", "rel", _rel),
    _rule(_N + rf"(\d{{1,2}})(?:(?:st|nd|rd|th)?\s+|\.\s*)({_MONTH})\.?(?:\s+(\d{{4}}))?(?![\w:/])", "date",
          lambda m, now: _dm(int(m[1]), _MONTHS.index(m[2][:3].lower()) + 1, int(m[3] or 0), now.date())),
    _rule(_N + rf"({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?![\w:/])(?!\.\d)", "date",
          lambda m, now: _dm(int(m[2]), _MONTHS.index(m[1][:3].lower()) + 1, 0, now.date())),
    _rule(_N + r"(\d{1,2})\.(\d{1,2})\.(?:(\d{4})(?!\d))?(?![\w:/])", "date",
          lambda m, now: _dm(int(m[1]), int(m[2]), int(m[3] or 0), now.date())),
    _rule(_N + r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?(?![\w:/])", "date",
          lambda m, now: _dm(int(m[1]), int(m[2]), int(m[3] or 0), now.date())),
    # time range: "5-6pm", "17:00-18:30", "from 5 to 6pm"; a bare "17-18" needs "at"/"from" or a date
    _rule(_N + r"((?:at|from)\s+|@\s*)?(\d{1,2})(?::(\d{2}))?\s*(?:([ap])\.?m\.?)?(?:\s*[-\u2013\u2014]\s*|\s+(?:to|until|till)\s+)"
          rf"(\d{{1,2}})(?::(\d{{2}}))?\s*(?:([ap])\.?m\.?)?(?![\w:/]|\.\d|\s+(?:{_MONTH})(?!\w))", "time", _range),
    _rule(_L + r"(?:(?:at|@)\s+)?noon(?!\w)", "time", lambda m, now: {"h": 12, "m": 0}),
    _rule(_N + r"(?:(?:at|@)\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?(?!\w)", "time",
          lambda m, now: {"h": int(m[1]) % 12 + (12 if m[3].lower() == "p" else 0), "m": int(m[2] or 0), "ampm": True}
          if 1 <= int(m[1]) <= 12 and int(m[2] or 0) <= 59 else None),
    _rule(_N + r"(?:(?:at|@)\s+)?(\d{1,2}):(\d{2})(?![\w:])", "time",
          lambda m, now: {"h": int(m[1]), "m": int(m[2]), "amb": _amb(m[1])} if int(m[1]) <= 23 and int(m[2]) <= 59 else None),
    _rule(_L + r"(?:at|@)\s+(\d{1,2})(?![\w:.,/]|\s*(?:st|nd|rd|th)\b)", "time",
          lambda m, now: {"h": int(m[1]), "m": 0, "amb": _amb(m[1])} if int(m[1]) <= 23 else None),
]


def find_date(text: str, now: datetime, dropped: set[str] = frozenset()) -> dict | None:
    """The first date or time phrase not in `dropped` (lower case): {start, end, phrase, due: "yyyy-mm-dd", remind: local datetime or None}."""
    parts: list[tuple] = []  # (start, end, kind, value, is "tonight")
    for regex, kind, fn in _RULES:
        for m in regex.finditer(text):
            if any(m.start() < p[1] and p[0] < m.end() for p in parts):
                continue
            try:
                v = fn(m, now)
            except (ValueError, OverflowError):
                continue
            if v:
                parts.append((m.start(), m.end(), kind, v, m[0].lower() == "tonight"))
    parts.sort(key=lambda p: p[0])
    i = 0
    while i < len(parts):
        a = parts[i]
        got, end = {a[2]: a}, a[1]
        b = parts[i + 1] if i + 1 < len(parts) else None
        # a date and a time next to each other are one phrase
        if b and "rel" not in (a[2], b[2]) and a[2] != b[2] and _GAP.fullmatch(text[a[1]:b[0]]):
            got[b[2]], end = b, b[1]
            i += 1
        i += 1
        if text[a[0]:end].lower() in dropped:
            continue
        day, time, rel = got.get("date"), got.get("time"), got.get("rel")
        t = time and time[3]
        if t and t.get("bare") and not t["prefixed"] and not day:  # "2-3 items", "page 5-6"
            continue
        tonight = bool(day and day[4])
        if t:
            h = t["h"]
            if t.get("amb") and not tonight and 1 <= h <= 6:  # "at 3" is the afternoon
                h += 12
            if tonight and not t.get("ampm") and 1 <= h < 12:
                h += 12
        remind = None
        if rel:
            remind = rel[3]
            due = remind.date()
        elif day:
            due = day[3]
            if t:
                remind = datetime(due.year, due.month, due.day, h, t["m"])
        else:
            remind = now.replace(hour=h, minute=t["m"], second=0, microsecond=0)
            if remind <= now:
                remind += timedelta(days=1)
            due = remind.date()
        return {"start": a[0], "end": end, "phrase": text[a[0]:end], "due": due.isoformat(), "remind": remind}
    return None


# ---- repeat -------------------------------------------------------------------

_WD = ["mo", "tu", "we", "th", "fr", "sa", "su"]
_UNITS = {"d": ("day", "Daily"), "w": ("week", "Weekly"), "m": ("month", "Monthly"), "y": ("year", "Yearly")}


def _every_days(m):
    found = {_DAYS.index(d) for d in re.findall("|".join(_DAYS), m[1].lower())}
    return "w", 1, [_WD[d] for d in sorted(found)]


_PHRASES = [
    (re.compile(_L + r"every\s+(?:(\d+|other)\s+)?(day|week|month|year)s?(?!\w)", re.I | re.A),
     lambda m: (m[2][0].lower(), 1 if not m[1] else 2 if m[1].lower() == "other" else int(m[1]), None)),
    (re.compile(_L + r"(daily|weekly|monthly|yearly)(?!\w)", re.I | re.A), lambda m: (m[1][0].lower(), 1, None)),
    (re.compile(_L + rf"every\s+((?:{_DAY})(?:\s*(?:,|and|&)\s*(?:{_DAY}))*)(?!\w)", re.I | re.A), _every_days),
]


def find_repeat(text: str, dropped: set[str] = frozenset()) -> dict | None:
    """The first repeat phrase not in `dropped` (lower case): {start, end, phrase, rule: "w:1:mo,th"}."""
    best = None
    for regex, fn in _PHRASES:
        m = regex.search(text)
        if not m or m[0].lower() in dropped or (best and best["start"] <= m.start()):
            continue
        unit, n, days = fn(m)
        if not 1 <= n <= 365:
            continue
        rule = f"{unit}:{n}" + (":" + ",".join(days) if days else "")
        best = {"start": m.start(), "end": m.end(), "phrase": m[0], "rule": rule}
    return best


def first_occurrence(rule: str, today: date) -> str:
    """The first date on or after `today` for a new rule that has no due date yet."""
    p = rule.split(":")
    if p[0] == "w" and len(p) == 3:
        days = p[2].split(",")
        return next(d.isoformat() for d in (today + timedelta(days=n) for n in range(7)) if _WD[d.weekday()] in days)
    return today.isoformat()


def describe(rule: str) -> str:
    """"Weekly · Mon, Thu"; the rule itself when it is not one of the known forms."""
    try:
        unit, n, *extra = rule.split(":")
        word, adverb = _UNITS[unit]
        s = adverb if int(n) == 1 else f"Every {int(n)} {word}s"
        if extra:
            s += " · " + (", ".join(_DAYS[_WD.index(d)].title() for d in extra[0].split(",")) if unit == "w" else f"day {extra[0]}")
        return s
    except (ValueError, KeyError):
        return rule


# ---- the whole text -----------------------------------------------------------

def extract_tags(text: str) -> tuple[str, list[str]]:
    """Take `#word` tokens out of the text: "a #b c" -> ("a c", ["b"])."""
    tags: list[str] = []

    def take(m):
        t = m[2].strip().lstrip("#").strip().lower()[:30]
        if t and t not in tags:
            tags.append(t)
        return m[1]

    out = re.sub(r"(^|\s)#([\w-]+)(?=\s|$)", take, text)
    return re.sub(r"\s{2,}", " ", out).strip(), tags


def parse_shopping(raw: str) -> tuple[str, dict]:
    """A shopping item as the web app's parse.js reads it: #tags anywhere, the stores as the last `@word`s.

    The server gives a known store its usual spelling. The text may come back empty.
    """
    s, tags = extract_tags(raw)
    words = s.split()
    n = len(words)
    while n and len(words[n - 1]) > 1 and words[n - 1].startswith("@"):
        n -= 1
    text = " ".join(words[:n])
    if not text:
        return "", {}
    fields: dict = {"tags": tags} if tags else {}
    stores: dict[str, str] = {}
    for w in words[n:]:
        if name := w[1:].replace(",", ""):
            stores.setdefault(name.lower(), name[0].upper() + name[1:])
    if stores:
        fields["store"] = ", ".join(stores.values())
    return text, fields


def detect(raw: str, now: datetime, dropped: set[str] | None = None) -> tuple[dict | None, dict | None]:
    """The date match and the repeat match in `raw`, leaving out the phrases the user dropped.

    `dropped` holds phrases in lower case; those no longer in the text are removed from it (as in the web app).
    """
    dropped = set() if dropped is None else dropped
    low = raw.lower()
    dropped.difference_update({p for p in dropped if p not in low})
    rep = find_repeat(raw, dropped)
    # blank out repeat phrases (dropped ones too) so "every monday" is not read as the date "monday"
    spans = [(rep["start"], rep["end"])] if rep else []
    spans += [m.span() for p in dropped if find_repeat(p) for m in re.finditer(re.escape(p), raw, re.I)]
    masked = raw
    for a, b in spans:
        masked = masked[:a] + " " * (b - a) + masked[b:]
    return find_date(masked, now, dropped), rep


def utc_iso(local: datetime) -> str:
    """A local time as the server takes a reminder."""
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(raw: str, now: datetime, dropped: set[str] | None = None) -> tuple[str, dict]:
    """`raw` without its date, repeat and #tag words, and the fields they set (due, remind_at, repeat, tags).

    The text may come back empty (only tags were typed). A date phrase alone stays as the text.
    """
    found, rep = detect(raw, now, dropped)
    fields: dict = {}
    if found:
        fields["due"] = found["due"]
        if found["remind"]:
            fields["remind_at"] = utc_iso(found["remind"])
    if rep:
        fields["repeat"] = rep["rule"]
        fields.setdefault("due", first_occurrence(rep["rule"], now.date()))
    s = raw
    for m in sorted((m for m in (found, rep) if m), key=lambda m: -m["start"]):
        s = f"{s[:m['start']]} {s[m['end']:]}"
    text, tags = extract_tags(" ".join(s.split()) or raw.strip())
    if tags:
        fields["tags"] = tags
    return text, fields
