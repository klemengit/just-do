"""Calendar source providers: ics, caldav, google, outlook. Google and CalDAV can also write events."""

from __future__ import annotations

from datetime import datetime

import httpx

from . import caldav, google, ics, outlook
from .common import Conflict, ProviderError, ReauthRequired, Transient, WriteDenied

__all__ = [
    "Conflict", "ProviderError", "ReauthRequired", "Transient", "WriteDenied",
    "discover", "fetch", "ensure_fresh", "create", "update", "delete", "move", "occurrence", "load_scope", "WRITE_KINDS",
]

WRITE_KINDS = ("google", "caldav")
_WRITE = {"google": google, "caldav": caldav}

_PLAIN = {"ics": ics, "caldav": caldav}
_OAUTH = {"google": google, "outlook": outlook}


def _mod(kind: str):
    mod = _PLAIN.get(kind) or _OAUTH.get(kind)
    if mod is None:
        raise ProviderError(f"Unknown calendar kind: {kind}")
    return mod


async def discover(kind: str, creds: dict, client: httpx.AsyncClient) -> list[dict]:
    """Remote calendars of a source: [{remote_id, name, color}]."""
    return await _mod(kind).discover(creds, client)


async def fetch(kind: str, creds: dict, remote_id: str, start: datetime, end: datetime,
                client: httpx.AsyncClient) -> list[dict]:
    """Occurrences overlapping [start, end) (aware UTC datetimes)."""
    return await _mod(kind).fetch(creds, remote_id, start, end, client)


async def ensure_fresh(kind: str, creds: dict, cfg: dict, client: httpx.AsyncClient) -> tuple[dict, bool]:
    """Refresh the OAuth access token if under 60 s remain. (creds, changed)."""
    if kind in _OAUTH:
        return await _OAUTH[kind].ensure_fresh(creds, cfg, client)
    return creds, False


def _wmod(kind: str):
    mod = _WRITE.get(kind)
    if mod is None:
        raise ProviderError(f"{kind} calendars are read-only")
    return mod


async def create(kind: str, creds: dict, cal_remote: str, ev: dict, client: httpx.AsyncClient) -> dict:
    """Create `ev` (with our chosen `ext_id`) in the remote calendar. Returns the remote ref (id/href, etag)."""
    return await _wmod(kind).create(creds, cal_remote, ev, client)


async def update(kind: str, creds: dict, cal_remote: str, remote: dict, ev: dict, client: httpx.AsyncClient,
                 force: bool = False) -> dict:
    """Write our fields of `ev`. Raises Conflict when the ETag no longer matches (unless `force`)."""
    return await _wmod(kind).update(creds, cal_remote, remote, ev, client, force)


async def delete(kind: str, creds: dict, cal_remote: str, remote: dict, client: httpx.AsyncClient,
                 force: bool = False) -> None:
    """Delete the event (an occurrence's whole series). Gone already counts as done."""
    await _wmod(kind).delete(creds, cal_remote, remote, client, force)


async def move(kind: str, creds: dict, cal_remote: str, remote: dict, dest_remote: str,
               client: httpx.AsyncClient) -> dict:
    """Move the event (an occurrence's whole series) to another calendar of the same account. Google only."""
    if kind != "google":
        raise ProviderError(f"{kind} events cannot be moved between calendars")
    return await google.move(creds, cal_remote, remote, dest_remote, client)


async def occurrence(kind: str, creds: dict, cal_remote: str, remote: dict, ev: dict, op: str,
                     client: httpx.AsyncClient, force: bool = False) -> dict | None:
    """Write to an occurrence of a series. `op` is update/delete (this occurrence), update_following/
    delete_following (it and the later ones: the series ends before it and, for an edit, a new series
    `ev["new_ext_id"]` starts with it) or update_all/delete_all (the whole series). `ev` carries the
    occurrence's original start (`occurrence_start`). Returns the new remote ref of the occurrence, or None.
    """
    return await _wmod(kind).occurrence(creds, cal_remote, remote, ev, op, client, force)


async def load_scope(kind: str, creds: dict, client: httpx.AsyncClient) -> str | None:
    """OAuth scopes of the current grant when the provider can tell (Google), else None."""
    if kind == "google":
        return await google.load_scope(creds, client)
    return None
