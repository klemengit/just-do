# Deploy

The app runs on a small Linux VPS (a Debian or Ubuntu style system with systemd, reached as `ssh vps`) as a system service. The
server listens on `127.0.0.1:8000` only. Tailscale publishes it inside the
tailnet at `https://<host>.<tailnet>.ts.net:8443`. Nothing is open to the
internet. This URL is the base URL for the PWA and the Android app.

Layout on the VPS:

- `/srv/todo/app`: symlink to the running release, `/srv/todo/releases/<tag>`,
  with `server`, `web` and `mcp`, owned by `todo`.
- `/srv/todo/app/server/.venv`: Python venv, built with `uv` (`/usr/local/bin/uv`).
- `/srv/todo/data`: `todo.db`, `vapid.json` and the backups.

## Service

`/etc/systemd/system/todo.service`:

```ini
[Unit]
Description=Todo server
After=network-online.target
Wants=network-online.target

[Service]
User=todo
Group=todo
WorkingDirectory=/srv/todo/app/server
ExecStart=/srv/todo/app/server/.venv/bin/todo-server
Restart=on-failure
RestartSec=5
Environment=TODO_DB=/srv/todo/data/todo.db
Environment=TODO_WEB_DIR=/srv/todo/app/web
Environment=TODO_PORT=8000
Environment=TODO_TZ=<your time zone, e.g. Europe/Berlin>
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/srv/todo/data
PrivateTmp=yes
UMask=0077

[Install]
WantedBy=multi-user.target
```

Files made before `UMask=0077` (the database, its backups and `vapid.json`) must be closed to other accounts once, then
the service restarted:

```bash
ssh vps 'chmod 600 /srv/todo/data/todo.db* /srv/todo/data/vapid.json; chmod 700 /srv/todo/data; systemctl daemon-reload; systemctl restart todo'
```

```bash
ssh vps 'systemctl status todo; journalctl -u todo -n 50 --no-pager'
```

## Tailscale

Port 443 may be used by something else on the host, so this guide uses 8443.
Run once on the VPS:

```bash
ssh vps 'tailscale serve --bg --https=8443 http://127.0.0.1:8000; tailscale serve status'
```

## Deploy an update

The VPS deploys itself from GitHub. Nothing needs SSH access to the VPS.

1. Bump `VERSION` in `web/todo/sw.js`. It has the form `0.MINOR.PATCH`: raise
   MINOR for a new feature (`0.12.0` to `0.13.0`), PATCH for a fix
   (`0.12.0` to `0.12.1`). Phones fetch the new files only when it changes.
2. Commit, tag the commit with the same version, and push both:

```bash
git tag v0.31.0 && git push origin master v0.31.0
```

**Whoever can push a `v*` tag to the repository the server follows runs code on the server** (as the `todo` user, with
the database and every user's data). Point `TODO_REPO` at your own fork, give nobody else write access, and protect
tags in the repository settings (GitHub: Settings, Rules, Rulesets, restrict creation and updates of tags `v*` to
yourself). Never follow a repository you do not control.

Within 2 minutes the VPS deploys the newest `v*` tag. Pushing `master`
without a tag deploys nothing. A tag whose `VERSION` in `web/todo/sw.js` does not
match is refused.

Each run of `todo-deploy` (`deploy/todo-deploy`, started by
`todo-deploy.timer` every 2 minutes):

1. Fetches the tags into `/srv/todo/src` with a read-only GitHub deploy key.
2. Unpacks `server`, `web` and `mcp` of the newest tag into
   `/srv/todo/releases/<tag>` and builds the venv there (`uv sync --frozen`).
3. Backs up the database to `todo.db.bak-<date>-<tag>`.
4. Points the symlink `/srv/todo/app` at the new release and restarts `todo`.
5. Checks that `sw.js` serves the new version. If not, it points the symlink
   back, restarts, and skips that tag from then on (fix it with a new tag).

From a machine with SSH access to the VPS (the laptop), start it at once after
`git push` instead of waiting for the timer; the command returns when the
deploy is done. Without SSH access, wait for the timer.

```bash
ssh vps 'systemctl start todo-deploy'
```

It keeps the 5 newest releases. See what it did:

```bash
ssh vps 'journalctl -u todo-deploy -n 30 --no-pager; ls -l /srv/todo/app'
```

Roll back by hand to an older release (the next new tag deploys as usual):

```bash
ssh vps 'ln -sfn /srv/todo/releases/v0.30.0 /srv/todo/app && systemctl restart todo'
```

### Install or update the deploy job

Tags do not update the script and units in `deploy/`. Install them by hand:

```bash
scp deploy/todo-deploy vps:/usr/local/sbin/todo-deploy
scp deploy/todo-deploy.service deploy/todo-deploy.timer vps:/etc/systemd/system/
ssh vps 'chmod 755 /usr/local/sbin/todo-deploy && systemctl daemon-reload && systemctl enable --now todo-deploy.timer'
```

The first deploy clones the repo, so run it once by hand with `TODO_REPO` set
(the timer has no repo URL and fails until the clone exists):

```bash
ssh vps 'TODO_REPO=git@github.com:<you>/just-do.git /usr/local/sbin/todo-deploy'
```

The deploy key was made once on the VPS and added to GitHub read-only:

```bash
ssh vps 'install -d -o todo -g todo -m 700 /srv/todo/.ssh && runuser -u todo -- ssh-keygen -q -t ed25519 -N "" -C todo-vps-deploy -f /srv/todo/.ssh/github_deploy && ssh-keyscan -t ed25519 github.com > /srv/todo/.ssh/known_hosts && chown todo:todo /srv/todo/.ssh/known_hosts'
gh repo deploy-key add <(ssh vps cat /srv/todo/.ssh/github_deploy.pub) -R <you>/just-do -t vps-deploy
```

### Manual deploy (fallback)

Back up the database, copy the code into the running release and restart.
`/srv/todo/app` is a symlink, so keep the trailing `/` on the paths:

```bash
ssh vps 'B=/srv/todo/data/todo.db.bak-$(date +%F-%H%M); /srv/todo/app/server/.venv/bin/python -c "import sqlite3,sys; s=sqlite3.connect(\"/srv/todo/data/todo.db\"); d=sqlite3.connect(sys.argv[1]); s.backup(d); d.close()" $B && chown todo:todo $B'
rsync -az --delete --exclude tests web/ vps:/srv/todo/app/web/
rsync -az --exclude .venv --exclude __pycache__ --exclude .pytest_cache --exclude '*.db' server/ vps:/srv/todo/app/server/
ssh vps 'chown -R todo:todo /srv/todo/app/ && cd /srv/todo/app/server && runuser -u todo -- uv sync --no-dev && systemctl restart todo && systemctl is-active todo'
```

## The chat service (optional)

The chat is a separate service with its own users, database and install. Todo does not run it and needs nothing from it.
Todo has three points of contact:

- **The bridge.** The chat service reads and changes a user's tasks through `/api/bridge/*` with a bridge key. Make the key
  on the VPS, as the user of todo, and give the file to the chat service (it is never printed; an older key stops working):

  ```bash
  ssh vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin bridge-key alice --out /srv/todo/data/bridge.key'
  ```

  `--revoke` removes the key. The bridge is closed on the public listener.
- **The link.** Set `TODO_CHAT_URL` to the address of the chat app, for example in `/etc/systemd/system/todo.service.d/chat.conf`
  (`[Service]` and `Environment=TODO_CHAT_URL=https://<host>.<tailnet>.ts.net:8444/chat/`), then `systemctl daemon-reload &&
  systemctl restart todo`. With it, the todo app shows "Open Chat", and `/chat/` is a page with that address. Without it
  there is no link and no `/chat/`.
- **Old chat data in `todo.db`.** Older versions kept the chat in `todo.db`. Todo leaves it there. Once the chat runs
  on its own, delete it (this cannot be undone; older backups still have it). The first command only shows what would go:

  ```bash
  ssh vps 'cd /srv/todo/data && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- /srv/todo/app/server/.venv/bin/todo-admin purge-chat'
  ssh vps 'cd /srv/todo/data && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- /srv/todo/app/server/.venv/bin/todo-admin purge-chat --yes'
  ```

  `TODO_CHAT` is ignored.

Install and update of the chat service itself are described with the chat service, not here.

## Backups and restore

Backups are the `todo.db.bak-*` files in `/srv/todo/data`, next to the
database. They are on the same disk, so they do not protect against losing the VPS.
`deploy/todo-backup` copies the database to the laptop every day and keeps 14 copies in `~/.local/share/todo-backup`. Set
the path in the service file, then, in the repository:

```bash
cp deploy/todo-backup.service deploy/todo-backup.timer ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now todo-backup.timer
```

It uses the SSH name `vps`; set `TODO_BACKUP_HOST` for another one.

Restore:

```bash
ssh vps 'systemctl stop todo && cp /srv/todo/data/todo.db.bak-YYYY-MM-DD-HHMM /srv/todo/data/todo.db && chown todo:todo /srv/todo/data/todo.db && systemctl start todo && systemctl is-active todo'
```

## Users and lists

Run `todo-admin` on the VPS as the `todo` user with `TODO_DB` set. Each
command asks for a password. Each new user gets an "Inbox" list.

```bash
ssh -t vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin add-user alice --display-name "Alice"'
ssh -t vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin create-list Shopping --kind shopping --members alice,bob'
ssh vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin list-users'
```

Other commands: `passwd <user>`, `revoke-tokens <user>` (logs the user out on
all devices).

An AI agent user can have a human owner. The owner is a member of every list
the agent is a member of, and the agent cannot remove the owner. Setting the
owner adds the owner to all existing lists of the agent, and renames its
default "Inbox" to "<display name> inbox". Example, owner `alice` for `agent`:

```bash
ssh vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin set-owner agent alice'
```

Remove the owner with `set-owner agent --clear`.

## Push notifications

The server creates a VAPID key pair on first start and stores it in
`/srv/todo/data/vapid.json` (mode 600, owned by `todo`). Keep this file. If
you delete it, a new pair is made and every phone must subscribe again. The
file is in the data folder, so the backup copy above includes it.

## Email reminders

A task can also send its reminder by email. The server sends it over SMTP
through any mail provider that gives you an SMTP login (the example uses mailbox.org). Without these settings the option is hidden in the app and
reminders stay push only.

1. At your mail provider, create an alias (Settings > Email addresses), for example
   `todo@yourdomain`. This is the "From" address.
2. Create an app password for "todo" (Settings > Account >
   Security > App passwords). The server logs in with it, not with your
   normal password.
3. On the VPS, create the secrets file. Only root can read it. Replace the
   values in angle brackets:

```bash
ssh vps 'install -d -m 755 /etc/todo && install -m 600 /dev/null /etc/todo/mail.env'
ssh vps 'cat > /etc/todo/mail.env' <<'ENVFILE'
TODO_SMTP_HOST=smtp.mailbox.org
TODO_SMTP_PORT=465
TODO_SMTP_USER=<your SMTP login address>
TODO_SMTP_PASSWORD=<the app password>
TODO_SMTP_FROM=<the alias, e.g. todo@yourdomain>
TODO_PUBLIC_URL=https://<host>.<tailnet>.ts.net:8443
ENVFILE
```

4. Tell the service to read the file, then restart it:

```bash
ssh vps 'mkdir -p /etc/systemd/system/todo.service.d && printf "[Service]\nEnvironmentFile=/etc/todo/mail.env\n" > /etc/systemd/system/todo.service.d/mail.conf && systemctl daemon-reload && systemctl restart todo && systemctl is-active todo'
```

Port 465 uses SSL. For STARTTLS set `TODO_SMTP_PORT=587`. The reminder time in
the mail uses `TODO_TZ` (default: the server's time zone). A failed send shows
in `journalctl -u todo` as `email failed`; the push still goes out.

5. Each person sets their address in the app (Settings > Email for
   reminders). You can also set it as admin:

```bash
ssh vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin set-email alice alice@example.com'
```

Remove an address with `set-email <user> --clear`. `list-users` shows it.

## Give another person access

1. Share the `vps` machine with their Tailscale account (admin console,
   Machines, Share).
2. Create their account with `add-user` (above) and add them to the lists.
3. In the admin console under Access controls, limit them to port 8443. Add
   a grant like this and keep your existing entries:

```json
{ "src": ["bob@example.com"], "dst": ["vps"], "ip": ["tcp:8443"] }
```

Use the real login email. Check that the owner's own grant still covers
`vps`. They open `https://<host>.<tailnet>.ts.net:8443`.

## Android app

For the build and install steps see `android/README.md`.
