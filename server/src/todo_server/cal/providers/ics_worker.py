"""Child process that parses and expands iCalendar data (see ics.run_worker).

Reads one JSON request on stdin and writes one JSON answer on stdout. It has CPU and
memory limits of its own, and a time limit per event, so hostile data can only
hurt this process, which the parent kills at the deadline.
"""

from __future__ import annotations

import base64
import json
import resource
import sys
from datetime import datetime

import icalendar

from . import ics


def _limits() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (40, 40))
    resource.setrlimit(resource.RLIMIT_AS, (3 << 30, 3 << 30))


def _parse(parts: list[bytes], strict: bool) -> tuple[icalendar.Calendar, list[list[str]]]:
    if strict:
        return ics.parse_ics(parts[0]), []
    merged = icalendar.Calendar()
    uids: list[list[str]] = []
    for data in parts:
        found: list[str] = []
        uids.append(found)
        try:
            part = icalendar.Calendar.from_ical(data)
        except Exception:  # noqa: BLE001 - skip an unreadable resource, keep the others
            continue
        for sub in part.subcomponents:
            merged.add_component(sub)
            if sub.name == "VEVENT" and sub.get("UID") is not None:
                found.append(str(sub.get("UID")))
    return merged, uids


def handle(req: dict) -> dict:
    parts = [base64.b64decode(p) for p in req["parts"]]
    if req["op"] == "name":
        with ics._limit(15):
            cal = ics.parse_ics(parts[0])
        return {"name": ics._text(cal.get("X-WR-CALNAME")) or None}
    start = datetime.fromisoformat(req["start"])
    end = datetime.fromisoformat(req["end"])
    with ics._limit(15):
        cal, uids = _parse(parts, req["strict"])
    events = ics.expand_calendar(cal, start, end, event_sec=ics.EVENT_SEC, total_sec=ics.WORKER_SEC)
    return {"events": events, "uids": uids}


def main() -> None:
    _limits()
    try:
        out = handle(json.loads(sys.stdin.buffer.read()))
    except ics.ProviderError as exc:
        out = {"error": str(exc)}
    except ics._Slow:
        out = {"error": "The calendar is too large or too complex to read"}
    except Exception as exc:  # noqa: BLE001
        out = {"error": f"Could not read the calendar data: {type(exc).__name__}"}
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()
