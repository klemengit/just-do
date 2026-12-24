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

## `jd`: tasks

`jd` shows Inbox, Next, Projects and Lists (and Today when it is on in the app) in the terminal, with the app's keys: `j`/`k`, `x` tick, `a` add to the Inbox, `e` edit the text, `d` set the due date, `m` move the task,
`g i`/`g t`/`g n`/`g p`/`g l` screens (also `h`/`l` and `1`..`9`), `c` + letter for a context on Next (`c a` all), `r` refresh, `q` or Esc quit.
`A` switches the area (All, Work, Personal ...) for Today, Next and Projects; the choice is kept per machine.
Enter on a task shows its details (full text, due, reminder, context, area, state, repeat, tags, notes): `e` edit the
text, `n` the notes, `d` due, `m` move, `x` done, `j`/`k` scroll, Esc or `h` back, `q` quit. Text and notes open in an
editor that wraps: arrows move by character and row, Home/End by row, Enter saves, Esc cancels (existing line breaks
in notes stay; new ones cannot be typed).
On adding (`a`) and editing text (`e`), words are read as in the web app's quick add and taken out of the text: a date
or time (`fri`, `25.12`, `tomorrow at 9`; a time also sets a reminder), a repeat (`every week`, `every mon and thu`)
and `#tags`. `@word` is not read; set a context in the app.
On Projects, Enter opens a project's open steps (`x` tick, `a` add a step, Esc or Backspace back). `o` on a step
(also in its details) opens its project.
Lists shows your other lists, as the app does (all but the Inbox and Tasks, shared ones too; not filtered by area).
Enter opens a list: open items grouped by first `#tag`, then, in a shopping list, by store. `x` tick, `a` add to
this list, `e` edit, `m` move, Enter details, Esc or Backspace back. In a shopping list `a` and `e` read `#tags` and a
trailing `@store` (in `e` it replaces the store) instead of dates.
`s` picks an item's store (type to filter or name a new one; Enter sets it, Space adds or removes it), then moves on to the next item without one.
It uses the standard library only, so it opens at once: it shows the last download and refreshes in the background.
`jd --bar` prints the Today count (the Inbox count when Today is off) for a Waybar custom module (`return-type: json`); jd sends signal 20 on quit.
Sign in once with `jd login` (same address and token files as above). Other editing stays in the app.
In the details `a` sets the area (`0` none, `1`-`9`; a project step follows its project). While typing in `a`/`e`, a found date or repeat is marked; `Ctrl+D` keeps it as text.

`m` moves the task to an open project (as its last step), out of its project ("No project") or to another of your own
task lists: type to filter, Up/Down (or `Ctrl+N`/`Ctrl+P`) move, Enter picks, Esc cancels.

### Speed

At import time `jd` loads only what the first frame (drawn from the cache) needs. Network, typed-text parsing and
similar modules are imported in the function that uses them. `tests/test_startup.py` fails when one of them is
imported at start again, or when the import or the screen rules get much slower. `jd --bench` prints the times.

`d` takes `today`, `tomorrow`, a weekday, `next week`, `in 3 days`, `25.12`, `25.12.2027` or `2027-01-31` (English,
as in the app), each with an optional time that also sets the reminder (`fri 9:00`, `tomorrow 14`, `25.12 8:30`;
`9:00` alone is today, or tomorrow once it has passed). As in the app, a date without a time and an empty line leave
the reminder; an empty line on a task without a date clears the reminder. In a prompt: arrows, Home/End, `Ctrl+U` clears, Enter saves, Esc cancels.

### Notifications

`jd --notify` runs in the background and shows each reminder of your open tasks and list items as a desktop
notification (`notify-send`; "Open" opens `jd`). It downloads every 5 minutes and uses the last download when offline.
Reminders more than 15 minutes old at start are counted in one "missed reminders" notification. Calendar events are
not included. `--once` checks once and exits; `--dry-run` prints instead of notifying. To run it at login:

    cp contrib/jd-notify.service ~/.config/systemd/user/
    systemctl --user daemon-reload && systemctl --user enable --now jd-notify

Tests: `cd tui && uv run pytest -q`.
