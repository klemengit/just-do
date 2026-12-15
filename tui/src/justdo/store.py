"""Local files: the stored token and the server address."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path


def config_dir() -> Path:
    env = os.environ.get("JUST_DO_CONFIG_DIR")
    if env:
        return Path(env)
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "just-do"


def config_path() -> Path:
    return config_dir() / "config.toml"


def read_server(path: Path | None = None) -> str | None:
    """The `server` key of just-do's config file; other keys are ignored. None when missing or unreadable."""
    try:
        with open(path or config_path(), "rb") as f:
            v = tomllib.load(f).get("server")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return v.rstrip("/") if isinstance(v, str) and v else None


def resolve_server(server_arg: str | None = None) -> str:
    """--server, else `server` in the config file, else empty."""
    return (server_arg or read_server() or "").rstrip("/")


# ---- token ------------------------------------------------------------

def _private_dir() -> Path:
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def load_token() -> str | None:
    try:
        return (config_dir() / "token").read_text().strip() or None
    except OSError:
        return None


def save_token(token: str, username: str = "") -> None:
    d = _private_dir()
    for name, text in (("token", token), ("user", username)):
        if not text:
            continue
        tmp = d / (name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, d / name)


def clear_token() -> None:
    (config_dir() / "token").unlink(missing_ok=True)


def last_username() -> str:
    try:
        return (config_dir() / "user").read_text().strip()
    except OSError:
        return ""
