"""Email reminders over SMTP (stdlib smtplib), configured from the environment.

TODO_SMTP_HOST, TODO_SMTP_PORT (465 = SSL, otherwise STARTTLS), TODO_SMTP_USER,
TODO_SMTP_PASSWORD, TODO_SMTP_FROM, TODO_PUBLIC_URL (link in the mail).
"""

from __future__ import annotations

import os
import smtplib
from datetime import datetime
from email.message import EmailMessage

from . import repeat


def configured() -> bool:
    return bool(os.environ.get("TODO_SMTP_HOST"))


def _port() -> int:
    try:
        return int(os.environ.get("TODO_SMTP_PORT") or 465)
    except ValueError:
        return 465


def build_reminder(to: str, item: dict) -> EmailMessage:
    """Build the reminder mail for `item` (keys: text, notes, due, remind_at, list_name)."""
    zone = repeat.tz()
    lines = [item["text"], ""]
    if item.get("remind_at"):
        when = datetime.fromisoformat(item["remind_at"].replace("Z", "+00:00")).astimezone(zone)
        lines.append(f"Reminder: {when:%a %d %b %Y, %H:%M} ({zone.key})")
    if item.get("due"):
        lines.append(f"Due: {item['due']}")
    lines.append(f"List: {item['list_name']}")
    if item.get("notes"):
        lines += ["", item["notes"]]
    url = (os.environ.get("TODO_PUBLIC_URL") or "").strip()
    if url:
        lines += ["", url]
    msg = EmailMessage()
    msg["Subject"] = "Reminder: " + " ".join(item["text"].split())
    msg["From"] = os.environ.get("TODO_SMTP_FROM") or os.environ.get("TODO_SMTP_USER") or "todo@localhost"
    msg["To"] = to
    msg.set_content("\n".join(lines) + "\n")
    return msg


def build_event_reminder(to: str, title: str, when: str, all_day: bool, calendar: str, location: str | None,
                         path: str) -> EmailMessage:
    """Short plain mail for a calendar event reminder. `when` is "HH:MM" or a date text; `path` is the app link path."""
    title = " ".join((title or "(no title)").split())
    lines = [title, "", f"When: {when}" + (" (all day)" if all_day else ""), f"Calendar: {calendar}"]
    if location:
        lines.append(f"Where: {location}")
    base = (os.environ.get("TODO_PUBLIC_URL") or "").strip().rstrip("/")
    if base:
        lines += ["", base + path]
    msg = EmailMessage()
    msg["Subject"] = f"{title} at {when}" if not all_day else f"{title} today"
    msg["From"] = os.environ.get("TODO_SMTP_FROM") or os.environ.get("TODO_SMTP_USER") or "todo@localhost"
    msg["To"] = to
    msg.set_content("\n".join(lines) + "\n")
    return msg


def send(msg: EmailMessage) -> None:
    """Blocking send of one message. Raises on any failure."""
    host, port = os.environ["TODO_SMTP_HOST"], _port()
    user, password = os.environ.get("TODO_SMTP_USER"), os.environ.get("TODO_SMTP_PASSWORD")
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=20)
    else:
        smtp = smtplib.SMTP(host, port, timeout=20)
    with smtp:
        if port != 465:
            smtp.starttls()
        if user:
            smtp.login(user, password or "")
        smtp.send_message(msg)
