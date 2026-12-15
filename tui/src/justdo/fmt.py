"""Small text helpers: relative times and big digits."""

from __future__ import annotations

import time

DIGITS = {
    "0": ("█▀█", "█ █", "▀▀▀"), "1": ("▄█ ", " █ ", "▄█▄"), "2": ("▀▀█", "█▀▀", "▀▀▀"),
    "3": ("▀▀█", " ▀█", "▀▀▀"), "4": ("█ █", "▀▀█", "  ▀"), "5": ("█▀▀", "▀▀█", "▀▀▀"),
    "6": ("█▀▀", "█▀█", "▀▀▀"), "7": ("▀▀█", "  █", "  ▀"), "8": ("█▀█", "█▀█", "▀▀▀"),
    "9": ("█▀█", "▀▀█", "▀▀▀"),
}


def big(code: str) -> str:
    """Three-line large digits for a code; other characters are shown as a gap."""
    rows = ["", "", ""]
    for ch in code:
        g = DIGITS.get(ch, ("   ", "   ", "   "))
        for i in range(3):
            rows[i] += g[i] + "  "
    return "\n".join(r.rstrip() for r in rows)


def _span(secs: float) -> str:
    secs = abs(secs)
    if secs < 60:
        return f"{int(secs)} s"
    if secs < 3600:
        return f"{int(secs // 60)} min"
    if secs < 86400:
        return f"{int(secs // 3600)} h"
    return f"{int(secs // 86400)} d"


def ago(ms: float | None, now: float | None = None) -> str:
    """'2 h ago' for a time in milliseconds since the epoch; '-' when unknown."""
    if not ms:
        return "-"
    now = time.time() if now is None else now
    secs = now - ms / 1000
    return "just now" if abs(secs) < 5 else (f"{_span(secs)} ago" if secs > 0 else f"in {_span(secs)}")


def left(ms: float | None, now: float | None = None) -> str:
    """Time left until an expiry in ms: '4 min', or 'expired'."""
    if not ms:
        return "-"
    now = time.time() if now is None else now
    d = ms / 1000 - now
    return "expired" if d <= 0 else _span(d)
