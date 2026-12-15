"""Calendar settings from the environment, read at call time."""

from __future__ import annotations

import os

WINDOW_PAST_DAYS = 60
WINDOW_FUTURE_DAYS = 400


def provider_cfg(kind: str) -> dict:
    """Settings of one OAuth app, passed to the providers as `cfg` (empty for other kinds)."""
    env = os.environ.get
    if kind == "google":
        return {"client_id": env("CAL_GOOGLE_CLIENT_ID") or "", "client_secret": env("CAL_GOOGLE_CLIENT_SECRET") or ""}
    if kind == "outlook":
        return {
            "client_id": env("CAL_MS_CLIENT_ID") or "",
            "client_secret": env("CAL_MS_CLIENT_SECRET") or "",
            "tenant": env("CAL_MS_TENANT") or "common",
        }
    return {}


def oauth_enabled(kind: str) -> bool:
    c = provider_cfg(kind)
    return bool(c.get("client_id") and c.get("client_secret"))


def refresh_minutes() -> float:
    try:
        return float(os.environ.get("CAL_REFRESH_MIN") or 10)
    except ValueError:
        return 10.0


def public_url() -> str:
    return (os.environ.get("TODO_PUBLIC_URL") or "").rstrip("/")
