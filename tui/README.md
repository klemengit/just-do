# just-do

Terminal app for the todo system: Approvals, Devices and Sign-ins. Install: `uv tool install --reinstall ./tui`
(from the repository root).

## Address and sign-in

Address: `--server URL`, else `server` in `~/.config/just-do/config.toml`. Create the file once:

    mkdir -p ~/.config/just-do && printf 'server = "https://TODO-HOST:8443"\n' > ~/.config/just-do/config.toml

Other keys in that file are ignored. The app asks for your todo username and password once and keeps the token in
`~/.config/just-do/token` (mode 0600). `L` signs in again.

## Sections

1. **Approvals**: pending public sign-ins with the 6-digit code, the device the server saw and the name it gave
   itself. `a` approves, `r` rejects. A new one switches the app to this section.
2. **Devices**: per user, tailnet or public, last use, last IP. `x` revokes.
3. **Sign-in attempts**: the 7-day summary, per-day counts and recent events (the same data as the admin app).

The sections need an admin user and the private (tailnet) address. The server refuses them on the public address.

Tests: `cd tui && uv run pytest -q`.
