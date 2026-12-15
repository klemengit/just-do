# todo-mcp

An MCP server (stdio) that lets Claude read and change the todo app.
It calls the REST endpoints of the todo server (see `../docs/API.md`), so
changes show up on the phones at their next sync.

Tools: `lists`, `items`, `add` (accepts many items, `milk @hofer` quick-add
syntax; optional due, remind_at, notes), `update`, `suggest` (a Clarify suggestion on an Inbox item), `delete`, `create_list`, `share`, `unshare`, `users`.

## Environment variables

| Variable | Example |
|---|---|
| `TODO_URL` | `https://<host>.<tailnet>.ts.net:8443` |
| `TODO_USER` | `agent` |
| `TODO_PASSWORD` | the user's password |

The server logs in on first use, keeps the token in memory and logs in again
after a 401. Tokens do not expire on the server.

## Register with Claude Code

```
claude mcp add todo --scope user \
  -e TODO_URL=https://<host>.<tailnet>.ts.net:8443 \
  -e TODO_USER=agent \
  -e TODO_PASSWORD='...' \
  -- uv run --directory <path to the repo>/mcp todo-mcp
```

The machine must be on the tailnet to reach the URL.

## Use a separate user

Create a user `agent` and share only the lists you want Claude to see. It
then cannot touch your personal lists. On the server:

```
cd server
uv run todo-admin add-user agent --display-name Agent   # asks for the password
```

Then add `agent` as a member of the lists it should see (`POST
/api/lists/{id}/members`, see `../docs/API.md`). `add-user` also gives the
agent its own empty "Inbox" list.
