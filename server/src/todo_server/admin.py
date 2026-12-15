"""todo-admin: manage users and lists."""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import sqlite3
import stat
import sys
from pathlib import Path

from . import bridge, db


def _connect() -> sqlite3.Connection:
    path = db.default_db_path()
    db.init_db(path)
    return db.connect(path)


def _ask_password() -> str:
    pw = getpass.getpass("Password: ")
    if pw != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match.")
    if not pw:
        sys.exit("Password must not be empty.")
    return pw


def _user(conn, username: str) -> sqlite3.Row:
    row = db.get_user_by_name(conn, username)
    if row is None:
        sys.exit(f"No such user: {username}")
    return row


def cmd_add_user(conn, args) -> None:
    if db.get_user_by_name(conn, args.username):
        sys.exit(f"User exists: {args.username}")
    uid = db.add_user(conn, args.username, _ask_password(), args.display_name)
    print(f"Created user {args.username} (id {uid}) with list Inbox.")


def cmd_passwd(conn, args) -> None:
    user = _user(conn, args.username)
    pw = _ask_password()
    with db.tx(conn):
        conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (db.hash_password(pw), user["id"]))
        n = db.end_logins(conn, user["id"])
    print(f"Password changed. {n} login(s) and all push subscriptions of {args.username} ended; every device must sign in again.")
    if conn.execute("SELECT 1 FROM bridge_keys WHERE user_id = ?", (user["id"],)).fetchone():
        print(f"The bridge key of {args.username} still works. Renew or remove it with: todo-admin bridge-key {args.username}")


def cmd_set_email(conn, args) -> None:
    user = _user(conn, args.username)
    if args.clear == bool(args.address):
        sys.exit("Give an ADDRESS, or --clear (not both).")
    try:
        email = db.clean_email(args.address)
    except ValueError as e:
        sys.exit(str(e).capitalize() + ".")
    with db.tx(conn):
        conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, user["id"]))
    print(f"{args.username} has no email." if email is None else f"{args.username} email is now {email}.")


def cmd_list_users(conn, args) -> None:
    for r in conn.execute("SELECT * FROM users ORDER BY id"):
        print(f"{r['id']}\t{r['username']}\t{r['display_name']}\t{'admin' if r['is_admin'] else ''}\t{r['email'] or ''}")


def cmd_revoke_tokens(conn, args) -> None:
    user = _user(conn, args.username)
    with db.tx(conn):
        n = db.end_logins(conn, user["id"])
    print(f"Revoked {n} token(s) and the push subscriptions.")


def cmd_set_admin(conn, args) -> None:
    user = _user(conn, args.username)
    try:
        db.set_admin(conn, user["id"], not args.off)
    except ValueError as e:
        sys.exit(str(e).capitalize() + ".")
    print(f"{args.username} is {'no longer' if args.off else 'now'} an admin.")


def cmd_set_owner(conn, args) -> None:
    user = _user(conn, args.username)
    if args.clear == (args.owner is not None):
        sys.exit("Give an OWNER username, or --clear (not both).")
    owner = None if args.clear else _user(conn, args.owner)["id"]
    try:
        db.set_owner(conn, user["id"], owner)
    except ValueError as e:
        sys.exit(str(e).capitalize() + ".")
    print(f"{args.username} has no owner." if args.clear else f"{args.username} is now owned by {args.owner}.")


def cmd_create_list(conn, args) -> None:
    names = [n.strip() for n in args.members.split(",") if n.strip()]
    if not names:
        sys.exit("--members needs at least one username.")
    ids = [_user(conn, n)["id"] for n in names]
    with db.tx(conn):
        list_id = db.create_list(conn, args.name, args.kind, ids)
    print(f"Created list {args.name} ({list_id}).")


def _write_secret(path: str, text: str) -> None:
    """Write a secret to a file only its owner can read. An existing file keeps its owner, so a key can be renewed
    in place; a link or a device is refused."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "w") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        os.fchmod(fd, 0o600)  # before the secret is in it
        f.truncate(0)
        f.write(text)


def cmd_bridge_key(conn, args) -> None:
    user = _user(conn, args.username)
    if args.revoke == bool(args.out):
        sys.exit("Give --out FILE, or --revoke (not both).")
    if args.revoke:
        with db.tx(conn):
            found = bridge.revoke_key(conn, user["id"])
        print(f"Bridge key of {args.username} revoked." if found else f"{args.username} has no bridge key.")
        return
    try:
        with db.tx(conn):  # when the file cannot be written, the old key stays
            _write_secret(args.out, bridge.set_key(conn, user["id"]) + "\n")
    except OSError as e:
        sys.exit(f"Cannot write {args.out}: {e.strerror or e}. The old key, if any, still works.")
    print(f"New bridge key of {args.username} written to {args.out}. An older key no longer works.")


IN_USE_MS = 24 * 3600 * 1000
PURGE = (  # (label, table, condition); children first
    ("messages", "chat_messages", "1"),
    ("threads", "chat_threads", "1"),
    ("agent tokens", "tokens", "kind = 'agent'"),
    ("machines", "agent_machines", "1"),
    ("old heartbeats", "agent_heartbeat", "1"),
    ("chat settings", "settings", "key = 'chat_page_secret' OR key LIKE 'chat\\_notify\\_%' ESCAPE '\\'"),
)


def cmd_purge_chat(conn, args) -> None:
    """Delete the chat that older versions kept in this database (and its photo folders). Dry run without --yes."""
    path = Path(db.default_db_path())
    for p in (path.parent, path):
        if p.stat().st_uid != os.geteuid():
            sys.exit(f"{p} belongs to another user. Run this as the user of the service (sudo -u ...).")
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "agent_machines" in have:
        seen = conn.execute("SELECT MAX(last_seen) FROM agent_machines").fetchone()[0]
        if seen and db.now_ms() - seen < IN_USE_MS:
            sys.exit("A machine used the chat of this database in the last 24 hours. Is the chat service running "
                     "on its own database, and the agent signed in there? Nothing was deleted.")
    steps = [(label, table, cond) for label, table, cond in PURGE if table in have]
    for label, table, cond in steps:
        print(f"{conn.execute(f'SELECT COUNT(*) FROM {table} WHERE {cond}').fetchone()[0]:8} {label}")
    if "chat_threads" in have:
        for r in conn.execute("SELECT username, COUNT(*) n FROM chat_threads t JOIN users u ON u.id = t.user_id "
                              "GROUP BY u.id ORDER BY u.id"):
            print(f"         threads of {r['username']}: {r['n']}")
    folders = [d for d in (path.parent / "chat-photos", path.parent / "chat-lib") if d.is_dir() and not d.is_symlink()]
    for d in folders:
        print(f"{sum(len(files) for _, _, files in os.walk(d)):8} files in {d}")
    if not args.yes:
        print("Dry run: nothing was deleted. This is the chat of ALL users. Add --yes to delete it.")
        return
    conn.execute("PRAGMA secure_delete = ON")  # overwrite the deleted rows
    with db.tx(conn):
        for _, table, cond in steps:
            conn.execute(f"DELETE FROM {table} WHERE {cond}")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for d in folders:
        shutil.rmtree(d)
    print("Deleted. Older backups of this database still have the chat.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="todo-admin")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-user", help="create a user and their Inbox")
    a.add_argument("username")
    a.add_argument("--display-name")
    a.set_defaults(fn=cmd_add_user)
    a = sub.add_parser("passwd", help="change a password")
    a.add_argument("username")
    a.set_defaults(fn=cmd_passwd)
    a = sub.add_parser("set-email", help="set the address for email reminders (or --clear)")
    a.add_argument("username")
    a.add_argument("address", nargs="?")
    a.add_argument("--clear", action="store_true")
    a.set_defaults(fn=cmd_set_email)
    a = sub.add_parser("list-users")
    a.set_defaults(fn=cmd_list_users)
    a = sub.add_parser("revoke-tokens", help="log a user out everywhere")
    a.add_argument("username")
    a.set_defaults(fn=cmd_revoke_tokens)
    a = sub.add_parser("bridge-key", help="make the key with which the chat service reaches a user's tasks (or --revoke)")
    a.add_argument("username")
    a.add_argument("--out", metavar="FILE", help="file for the key (mode 0600); the key is never printed")
    a.add_argument("--revoke", action="store_true")
    a.set_defaults(fn=cmd_bridge_key)
    a = sub.add_parser("purge-chat", help="delete the chat that older versions kept in this database (dry run without --yes)")
    a.add_argument("--yes", action="store_true")
    a.set_defaults(fn=cmd_purge_chat)
    a = sub.add_parser("set-admin", help="make a user an admin (or --off)")
    a.add_argument("username")
    a.add_argument("--off", action="store_true")
    a.set_defaults(fn=cmd_set_admin)
    a = sub.add_parser("set-owner", help="make OWNER a member of all lists of a user (or --clear)")
    a.add_argument("username")
    a.add_argument("owner", nargs="?")
    a.add_argument("--clear", action="store_true")
    a.set_defaults(fn=cmd_set_owner)
    a = sub.add_parser("create-list")
    a.add_argument("name")
    a.add_argument("--kind", choices=["tasks", "shopping"], required=True)
    a.add_argument("--members", required=True, help="comma-separated usernames")
    a.set_defaults(fn=cmd_create_list)
    return p


def main(argv: list[str] | None = None) -> None:
    os.umask(0o077)  # database, backups and key files: owner only
    args = build_parser().parse_args(argv)
    conn = _connect()
    try:
        args.fn(conn, args)
    finally:
        conn.close()
