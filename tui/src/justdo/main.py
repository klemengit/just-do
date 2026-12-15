"""Command line entry: `just-do [--server URL]`."""

from __future__ import annotations

import argparse
import sys

from . import store


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="just-do", description="Terminal app for the todo system.")
    ap.add_argument("--server", help="todo server address (default: `server` in ~/.config/just-do/config.toml)")
    args = ap.parse_args(argv)
    server = store.resolve_server(args.server)
    if not server:
        sys.exit("just-do: no server address. Pass --server https://host:port, or create the config file:\n\n"
                 f"    mkdir -p {store.config_dir()} && "
                 f"printf 'server = \"https://HOST:PORT\"\\n' > {store.config_path()}")
    from .app import JustDo

    JustDo(server).run()
