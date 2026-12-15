"""In-process change notifier behind GET /api/events.

Writers (threadpool threads) call notify() after a commit; each open event
stream of an affected user wakes up on its own event loop. No data is passed.
"""

from __future__ import annotations

import asyncio
import threading

_lock = threading.Lock()
_subs: dict[int, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
_counter: dict[int, int] = {}


def version(uid: int) -> int:
    return _counter.get(uid, 0)


def subscribe(uid: int) -> asyncio.Event:
    ev = asyncio.Event()
    with _lock:
        _subs.setdefault(uid, set()).add((asyncio.get_running_loop(), ev))
    return ev


def unsubscribe(uid: int, ev: asyncio.Event) -> None:
    with _lock:
        subs = _subs.get(uid, set())
        for item in [s for s in subs if s[1] is ev]:
            subs.discard(item)
        if not subs:
            _subs.pop(uid, None)


def notify(uids) -> None:
    """Wake every open stream of these users. Safe from any thread."""
    with _lock:
        for uid in set(uids):
            _counter[uid] = _counter.get(uid, 0) + 1
            for loop, ev in list(_subs.get(uid, ())):
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass  # loop already closed


def close_all() -> None:
    """Wake all streams so they can end on shutdown."""
    global closing
    closing = True
    with _lock:
        for subs in _subs.values():
            for loop, ev in list(subs):
                try:
                    loop.call_soon_threadsafe(ev.set)
                except RuntimeError:
                    pass


closing = False
