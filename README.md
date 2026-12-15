# just-do

A self-hosted todo list and calendar for a person or a household. Both are installable web apps (PWAs) that work
offline and sync through a small FastAPI and SQLite server that you run yourself. There is no build step and no
external service needed.

## Features

- **Todo**: personal and shared lists, shopping lists grouped by store, Inbox, Today, search, multi-select, Trash
  (180 days), repeating tasks, due dates and reminders by push notification and optionally email.
- **Task method**: task states (waiting, later), Focus, subtasks, projects, Clarify for the Inbox, areas, weekly
  review. See `docs/gtd.md`.
- **Calendar**: shared calendars, month, week, day and agenda views, repeats, reminders, and sources from Google,
  Outlook, CalDAV and ICS feeds. See `docs/CALENDAR.md`.
- **Offline first**: every change is saved on the device and synced later. The newest change per field wins.
- **Users**: one account per person, created by an admin command (no public sign-up). An admin app at `/admin/`
  manages users and devices. Optional public access with device approval: `docs/public-access.md`.
- **Extras**: Android quick-add app (`android/`), MCP server for AI agents (`mcp/`), terminal app for approvals
  and devices (`tui/`), desktop quick-add shortcut (`desktop/`). A separate chat service, just-chat, can link to
  the apps through `/api/bridge/*` (optional).

## Run it locally

You need [uv](https://docs.astral.sh/uv/). It installs Python 3.14 for you.

```bash
cd server
export TODO_DB=dev.db
uv run todo-admin add-user ana --display-name Ana     # asks for a password
uv run todo-server
```

Open http://127.0.0.1:8000. The calendar is at `/calendar/`, the admin app at `/admin/`.

## Deploy to a VPS

The server runs as a systemd service. A small job on the VPS deploys each new `v*` tag from your Git repository.
Keep HTTPS in front of it, for example with Tailscale. Steps, backups, email reminders and extra users:
`docs/deploy.md`.

## Settings

All settings are environment variables.

| Variable | Meaning | Default |
|---|---|---|
| `TODO_DB` | database file | `~/.local/share/todo/todo.db` |
| `TODO_WEB_DIR` | folder with the web files | the `web/` folder of the repo |
| `TODO_HOST`, `TODO_PORT` | listen address | `127.0.0.1`, `8000` |
| `TODO_TZ` | time zone for "today" and reminders | the server's time zone |
| `TODO_DEFAULT_STORES` | stores offered to users who have not set their own, comma separated (for example `Aldi,Lidl`) | none |
| `TODO_VAPID_SUB` | contact address sent to push services | `mailto:admin@localhost` |
| `TODO_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_FROM` | email reminders | off |
| `TODO_PUBLIC_URL` | address used in emails | none |
| `TODO_PUBLIC_PORT`, `TODO_PUBLIC_HOST` | second listener for public access | off |
| `TODO_CHAT_URL` | link to a chat service | none |
| `CAL_REFRESH_MIN` | calendar refresh interval in minutes | `10` |

User management: `uv run todo-admin --help`.

## Tests

```bash
cd server && uv run pytest -q          # server
cd tui && uv run pytest -q             # terminal app
for f in web/tests/*.test.mjs web/calendar/tests/*.test.mjs; do node $f; done   # web logic
```

The browser tests (`web/tests/e2e.py`, Playwright) need a running server. The steps are at the top of that file.

## Layout

| Folder | What it is |
|---|---|
| `server/` | FastAPI and SQLite: API, sync, calendar, push, email, `todo-admin`. |
| `web/` | The apps: todo (`/`), `calendar/`, `admin/`. Plain JavaScript. |
| `deploy/` | Deploy and backup scripts with systemd units. |
| `docs/` | `API.md`, `CALENDAR.md`, `deploy.md`, `gtd.md`, `public-access.md`. |
| `tui/` | `just-do`, a terminal app (see `tui/README.md`). |
| `android/`, `mcp/`, `desktop/` | Optional extras, each with its own README. |

Internal names (the `todo` service, `/srv/todo`, `TODO_*` settings) keep the old project name.

## Licence

MIT. See `LICENSE`.
