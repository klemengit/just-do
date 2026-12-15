"""Web Push: VAPID keys, subscription storage and the reminder scheduler."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from urllib.parse import urlsplit

from . import db, links, mailer, sync

log = logging.getLogger("todo.push")

VAPID_SUB = "mailto:admin@localhost"
INTERVAL = 30  # seconds between scheduler runs


def load_vapid(path: Path) -> tuple[Vapid, str]:
    """Load the VAPID keypair from `path`, creating it (mode 600) on first use.

    Returns the Vapid object and the public key in the form browsers want
    as `applicationServerKey` (URL-safe base64 of the uncompressed point).
    """
    path = Path(path)
    if not path.exists():
        v = Vapid()
        v.generate_keys()
        pem = v.private_pem().decode()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"private_pem": pem}, f)
    pem = json.loads(path.read_text())["private_pem"]
    v = Vapid.from_pem(pem.encode())
    raw = v.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return v, base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


# Web Push services a browser can give us. A subscription endpoint is a URL the server will POST to,
# so anything else (an internal address, an attacker's host) is refused.
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com")
PUSH_HOST_SUFFIXES = (".push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")
MAX_ENDPOINT = 1024
MAX_SUBS_PER_USER = 10


def host_allowed(endpoint: str) -> str | None:
    """None if `endpoint` is an https URL on a known push service, else the reason it is refused."""
    if len(endpoint) > MAX_ENDPOINT:
        return "endpoint too long"
    try:
        u = urlsplit(endpoint)
        host, port = (u.hostname or "").lower().rstrip("."), u.port
    except ValueError:
        return "invalid endpoint"
    if u.scheme != "https" or u.username or u.password or port not in (None, 443):
        return "endpoint must be an https URL of a push service"
    if host not in PUSH_HOSTS and not host.endswith(PUSH_HOST_SUFFIXES):
        return "endpoint is not a known push service"
    return None


def resolve_host(host: str) -> None:
    """Raise links.UnsafeURL unless every address of `host` is public. Blocking (DNS)."""
    links.resolve_public(host, 443)


def endpoint_error(endpoint: str) -> str | None:
    """Reason a subscription endpoint is refused, or None. Does a DNS lookup, so not for the event loop."""
    why = host_allowed(endpoint)
    if why:
        return why
    try:
        resolve_host(urlsplit(endpoint).hostname)
    except links.UnsafeURL:
        return "endpoint does not resolve to a public address"
    return None


def utc_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def send_push(sub: dict, payload: dict, vapid: Vapid) -> None:
    """Blocking send of one push message. Raises WebPushException on failure, ValueError for a foreign host."""
    why = host_allowed(sub["endpoint"])
    if why:  # also guards rows stored before the check existed
        raise ValueError(why)
    webpush(
        subscription_info={"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
        data=json.dumps(payload),
        vapid_private_key=vapid,
        vapid_claims={"sub": os.environ.get("TODO_VAPID_SUB") or VAPID_SUB},
        ttl=24 * 3600,
        timeout=10,
    )


def send_emails(conn: sqlite3.Connection, it: sqlite3.Row) -> None:
    """Email the reminder to every member of the item's list who has an address. Failures are logged only."""
    rows = conn.execute(
        """SELECT DISTINCT u.email FROM users u JOIN list_members m ON m.user_id = u.id
           WHERE m.list_id = ? AND u.email IS NOT NULL AND u.email != ''""",
        (it["list_id"],),
    ).fetchall()
    for r in rows:
        try:
            mailer.send(mailer.build_reminder(r["email"], dict(it)))
        except Exception as e:  # noqa: BLE001
            log.warning("email failed (%s): %s", r["email"], e)


APPS = ("todo", "calendar")


def pick_subs(subs: list, app: str | None) -> list:
    """The subscriptions that should get a push of `app`: per user, that app's own, else all of the user's.

    Each installed app has its own service worker and endpoint; sending to the app's own keeps its
    notification style and actions. A user without a device for the app still gets it on any device.
    """
    own = {s["user_id"] for s in subs if app and s["app"] == app}
    return [s for s in subs if s["user_id"] not in own or s["app"] == app]


def notify_user(db_path: Path, vapid: Vapid, user_id: int, payload: dict, app: str | None = None) -> None:
    """Push `payload` to the subscriptions of one user (those of `app` if there are any). Never raises."""
    try:
        conn = db.connect(db_path)
        try:
            subs = pick_subs(conn.execute("SELECT * FROM push_subs WHERE user_id = ?", (user_id,)).fetchall(), app)
            for s in subs:
                try:
                    send_push(dict(s), payload, vapid)
                except WebPushException as e:
                    code = getattr(e.response, "status_code", None)
                    if code in (404, 410):
                        with db.tx(conn):
                            conn.execute("DELETE FROM push_subs WHERE endpoint = ?", (s["endpoint"],))
                    else:
                        log.warning("push failed (%s): %s", code, e)
                except Exception as e:  # noqa: BLE001
                    log.warning("push failed: %s", e)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        log.exception("push to user failed")


def run_once(db_path: Path, vapid: Vapid, now: str | None = None) -> int:
    """Send every due reminder once. Returns the number of reminders fired."""
    now = now or utc_iso()
    conn = db.connect(db_path)
    try:
        due = conn.execute(
            """SELECT i.id, i.text, i.notes, i.due, i.remind_at, i.remind_email, i.list_id, l.name AS list_name FROM items i
               JOIN lists l ON l.id = i.list_id
               WHERE i.remind_at IS NOT NULL AND i.remind_at <= ?
                 AND (i.reminded_at IS NULL OR i.reminded_at < i.remind_at)
                 AND i.done = 0 AND i.deleted = 0 AND l.deleted = 0""",
            (now,),
        ).fetchall()
        warned = False
        for it in due:
            try:
                # Mark first: a crash or a slow push service must not cause a second notification.
                with db.tx(conn):
                    conn.execute("UPDATE items SET reminded_at = ? WHERE id = ?", (now, it["id"]))
                subs = conn.execute(
                    """SELECT DISTINCT s.* FROM push_subs s JOIN list_members m ON m.user_id = s.user_id
                       WHERE m.list_id = ?""",
                    (it["list_id"],),
                ).fetchall()
                subs = pick_subs(subs, "todo")
                payload = {"title": it["text"], "body": it["list_name"], "item_id": it["id"], "list_id": it["list_id"]}
                for s in subs:
                    try:
                        send_push(dict(s), payload, vapid)
                    except WebPushException as e:
                        code = getattr(e.response, "status_code", None)
                        if code in (404, 410):
                            with db.tx(conn):
                                conn.execute("DELETE FROM push_subs WHERE endpoint = ?", (s["endpoint"],))
                        else:
                            log.warning("push failed (%s): %s", code, e)
                    except Exception as e:  # noqa: BLE001
                        log.warning("push failed: %s", e)
                if it["remind_email"]:
                    if not mailer.configured():
                        if not warned:
                            log.warning("email reminder skipped: TODO_SMTP_HOST is not set")
                            warned = True
                        continue
                    send_emails(conn, it)
            except Exception:  # noqa: BLE001 - one bad item must not stop everybody's reminders
                log.warning("reminder skipped for item %s", it["id"], exc_info=True)
        return len(due)
    finally:
        conn.close()


def wake_later_once(db_path: Path, today: str | None = None) -> int:
    """Return Later tasks whose date has come to Normal (UTC date). Returns how many."""
    conn = db.connect(db_path)
    try:
        with db.tx(conn):
            return sync.wake_later(conn, today or datetime.now(UTC).strftime("%Y-%m-%d"))
    finally:
        conn.close()


async def scheduler(db_path: Path, vapid: Vapid) -> None:
    while True:
        try:
            await asyncio.to_thread(wake_later_once, db_path)
        except Exception:  # noqa: BLE001
            log.exception("waking Later tasks failed")
        try:
            await asyncio.to_thread(run_once, db_path, vapid)
        except Exception:  # noqa: BLE001
            log.exception("reminder run failed")
        await asyncio.sleep(INTERVAL)
