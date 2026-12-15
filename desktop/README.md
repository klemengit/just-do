# desktop

A keyboard shortcut for Hyprland. Press it, type one line such as
`call dentist tuesday 14:00`, press Enter. Claude Code (headless, user `agent`)
adds the task through the todo MCP server. A desktop notification says what
was added. If anything fails, the text is saved to
`~/.local/share/todo-agent/failed.txt` and nothing is lost.

The laptop must be on the tailnet.

## 1. On the VPS: create the agent user

Run this from any machine that can `ssh vps`. It asks for a password. Keep it
for step 2.

```bash
ssh -t vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin add-user agent --display-name Agent'
```

Make yourself the owner of `agent` (replace `alice` with your username):

```bash
ssh vps 'cd /srv/todo/app/server && TODO_DB=/srv/todo/data/todo.db runuser -u todo -- .venv/bin/todo-admin set-owner agent alice'
```

This adds you as a member of every list the agent has now and of every list it
creates later. The agent's default "Inbox" is renamed "Agent inbox", and you see it
in the app. Tasks the agent adds there are visible to you.

To put tasks in one of your own lists instead: open the list in the app and
share it with `agent` (or ask Claude: "share list X with agent"). Then set
`TODO_DEFAULT_LIST` to that list name in step 2.

## 2. On the laptop

```bash
git clone <your repo URL> ~/just-do
curl -fsSL https://claude.ai/install.sh | bash     # Claude Code; skip if installed
claude                                             # log in once, then exit
mkdir -p ~/.config/todo-agent ~/.local/bin
cat > ~/.config/todo-agent/env <<'EOT'
TODO_URL=https://<host>.<tailnet>.ts.net:8443
TODO_USER=agent
TODO_PASSWORD=the-password-from-step-1
TODO_REPO=/home/YOU/todo
# optional:
# TODO_DEFAULT_LIST=Tasks
# TODO_MODEL=haiku
EOT
chmod 600 ~/.config/todo-agent/env
ln -sf ~/just-do/desktop/todo-agent-add ~/.local/bin/todo-agent-add
```

Edit `TODO_PASSWORD` and `TODO_REPO` in the env file. `uv` must be installed.

## 3. Key binding

Add to `~/.config/hypr/bindings.lua`. `SUPER SHIFT T` is taken by Omarchy
(Activity); check other keys with `omarchy menu keybindings --print`.

```lua
o.bind("SUPER + ALT + T", "Todo quick-add", "/home/YOU/.local/bin/todo-agent-add")
```

Apply with `hyprctl reload`, then check `hyprctl configerrors`.

## 4. Test

```bash
todo-agent-add buy milk tomorrow
```

A notification appears after a few seconds. With no text the script opens
Omarchy's text prompt (`omarchy-menu-input`). To use another prompt tool, set
`TODO_PROMPT_CMD` in the env file; it must print the typed text. Fallbacks
when the Omarchy prompt is missing: `walker --dmenu`, `fuzzel --dmenu`,
`zenity --entry`.

## Notes

- Claude only gets the tools `lists`, `add` and `update`, and no other MCP
  server (`--strict-mcp-config`).
- The model is `haiku` by default. Set `TODO_MODEL=sonnet` if it misreads dates.
- Failed texts are in `~/.local/share/todo-agent/failed.txt`, one per line.
