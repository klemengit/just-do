# Calendar

A shared, offline-first calendar on the todo server. It has Google, Outlook, CalDAV and ICS sources,
month, week, day and agenda views, create and edit, repeats, and reminders.

Same users and login as the todo app. The calendar is a **separate installable
PWA** at `/calendar/`; a person can install either app, or both.

## Goals

1. **Opens instantly, works offline.** Like the todo app: the calendar opens from
   the phone's cache and shows local data at once. Every event the user can see
   (a window of 60 days back and 400 days ahead) is stored on the device. Creating
   and editing events works offline and syncs later.
2. **Shared calendars.** Every calendar has members. A calendar is shared by adding
   a member, exactly like a todo list. This includes imported calendars: a user
   connects their Google account and shares one of its calendars with another user.
3. **Fast to scan, gesture-driven.** Same look as the todo app (tokens, sheets,
   chips, toasts, dark mode). Swipe between periods, tap to open, tap empty space
   to create, back gesture closes one layer.
4. **Todo link (not supported yet).** Open tasks with a due date do not show on the calendar.

## What works

- Server tables, sync, sharing and sources (Google, Outlook, CalDAV, ICS).
- Local calendars with full offline editing, including repeats and editing one
  occurrence of a repeating event.
- Writing to Google and CalDAV calendars (see below).
- Views: agenda, day, 3-day, week, month. Search.
- Reminders by push (see "Reminders").

## Not supported yet

- Outlook and ICS calendars are read-only.
- Editing or dragging one occurrence of a Google or CalDAV repeating series.
- New repeating events in a Google or CalDAV calendar.
- Showing open tasks with a due date on the calendar.

## Model

```
calendar: { id:uuid, name:str, color:"#rrggbb", kind:"local"|"google"|"outlook"|"caldav"|"ics",
            source_id:str|null, writable:bool, owner:user_id, members:[user_id,...],
            deleted:bool, deleted_at:int|null, rev:int,
            hidden:bool, my_color:"#rrggbb"|null, muted:bool,
            create_in:"outlook"|null }   (hidden, my_color, muted: the caller's own; create_in: see "New events in Outlook")
event:    { id:str, calendar_id:uuid, title:str, all_day:bool,
            start:str, end:str, tz:str|null,
            location:str, notes:str, url:str|null, meeting_url:str|null,
            attendees:[{email,name,status}]|null,
            repeat:str|null, repeat_until:"YYYY-MM-DD"|null, exdates:["YYYY-MM-DD",...]|null,
            series_id:str|null, occurrence_start:str|null,
            reminder:int|null, move_from:str|null,
            created_by:int|null, deleted:bool, deleted_at:int|null, rev:int }
```

`move_from`: id of the event this one replaces in a move to another account (see "Moving to another account"); `null` once the copy exists at its provider.

`reminder`: `null` = use the user's default, `-1` = none, `N >= 0` = minutes before (max 10080).

- **Times.** All-day: `start`/`end` are `"YYYY-MM-DD"`, `end` exclusive (a one-day
  event on 3 May has `end` 4 May). Timed: `"YYYY-MM-DDTHH:MM:SSZ"` (UTC). `tz` is the
  IANA zone the event was created in (local events) or comes from (sources); a
  repeating timed event repeats at the same local time in `tz` across DST.
- **Local events** (`kind: local` calendars) are stored as one row per series.
  `repeat` uses the todo repeat format (`d:N`, `w:N[:mo,th]`, `m:N[:DD]`, `y:N`,
  see API.md). `repeat_until` is the last allowed date (inclusive), `exdates` are
  occurrence dates (local, in `tz`) that were deleted. The **client** expands the
  series for display; the server expands them for reminders. IDs are
  client UUIDs.
- **Source events** are stored as one row **per occurrence**, materialised by the
  server; writes go through the push queue below. `id` is `<calendar_id>:<provider occurrence id>`, so
  it is stable across refreshes and unique per calendar. `series_id` and
  `occurrence_start` are set for occurrences of a repeating series; `repeat` is null
  (not filled).
- `writable` is false for Outlook and ICS calendars, and for Google/CalDAV calendars
  the account may not change (see "Writing to Google and CalDAV"). Changes to events
  of a non-writable calendar are rejected in sync.
- Membership: the creator/connector is `owner` and first member. Any member can add
  or remove members (same rule as lists). Only the owner can delete a source
  calendar; a non-owner member who "deletes" it just leaves it.
- Per-user view: `hidden` (not shown, still synced), `my_color` (colour override) and `muted` (no reminders from this calendar).
  Stored per membership, like `pinned` on lists.
- Credentials of sources (OAuth tokens, CalDAV passwords, ICS URLs) stay on the
  server and are never sent to clients. They are stored in the database (file mode
  600, like `vapid.json`).

## Sources (server side, REST, need a connection)

A source is one connected account or feed, owned by one user.

```
source: { id:str, kind:"google"|"outlook"|"caldav"|"ics", label:str,
          status:"ok"|"error"|"reauth", error:str|null, last_sync:int|null,
          reconnect_to_edit:bool, create_in:"outlook"|null,   (ICS only)
          calendars:[{ remote_id, name, color, writable?:bool, selected:bool, calendar_id:uuid|null }] }
```

- `GET /api/cal/sources` – the caller's own sources.
- `POST /api/cal/sources` – `{kind:"ics", url, name, create_in?}` or `{kind:"caldav", server,
  username, password}`. `webcal://` becomes `https://`. Discovers the remote
  calendars and returns the source. An ICS source has one remote calendar and it
  starts selected; CalDAV calendars start unselected.
- `PATCH /api/cal/sources/{id}` – `{create_in: "outlook"|null}`, owner only, ICS sources only (422 otherwise
  and for other values). Bumps the `rev` of the source's calendars so other devices get it by sync.
- `PUT /api/cal/sources/{id}/calendars` – `{selected:[remote_id,...]}`. Selecting a
  remote calendar creates its `calendar` row (owner = caller) and mirrors it;
  deselecting soft-deletes the calendar row and its events.
- `POST /api/cal/sources/{id}/refresh` – re-discovers and re-mirrors now.
- `DELETE /api/cal/sources/{id}` – removes the source and soft-deletes its calendars.
- `GET /api/cal/oauth/{google|outlook}/start` – `{url}` to open in the browser. The
  `state` parameter ties the flow to the caller (random, stored server-side, 10 min).
- `GET /api/cal/oauth/{google|outlook}/callback` – browser redirect target, no
  bearer token; exchanges the code, creates or updates the source (one per account
  email), discovers calendars, then redirects to `/calendar/#sources` (on failure `/calendar/?oauth_error=...#sources`).
  Redirect URI = `TODO_PUBLIC_URL` + this path.
- Config: `CAL_GOOGLE_CLIENT_ID`, `CAL_GOOGLE_CLIENT_SECRET`, `CAL_MS_CLIENT_ID`,
  `CAL_MS_CLIENT_SECRET`, `CAL_MS_TENANT` (default `common`). Unset = that kind is
  hidden. `GET /api/cal/config` → `{google:bool, outlook:bool}`.
- **Mirror.** A background loop refreshes every selected remote calendar every
  `CAL_REFRESH_MIN` minutes (default 10, `0` turns the loop off) over the window today−60 d … today+400 d.
  It upserts occurrences by `id` and bumps `rev` only when the content changed, and
  soft-deletes occurrences inside the window that disappeared. A failure sets the
  source `status`/`error` and keeps the old events. An expired Google/Outlook grant
  sets `status: "reauth"`.

## New events in Outlook (ICS feeds)

An ICS feed stays read-only. Its source can have **New events: Off / Outlook** (Settings >
Sources; column `cal_sources.create_in`, default Off). With Outlook on, the feed's calendar can be
picked for a new event in the editor and in quick add. The button then reads "Open in Outlook":
the app opens Outlook on the web in a new tab with title, time, location and notes filled in
(`web/calendar/outlook.js`), and saves nothing. The event appears here only after the user saves it in
Outlook and the feed updates. No Outlook login or API is used.

- The calendar JSON has `create_in` for the source's owner only; other members get `null`.
  `writable` stays false and the server still rejects writes to the calendar.
- Repeat, reminder and "send by" are hidden for such a calendar. The calendar is never the default
  unless it was the last one picked. An existing event can be sent there too: the editor offers the calendar, "Open in Outlook" opens the prefilled page, and then asks "Did you save it in Outlook?". Only "Yes, delete it here" deletes the original; "Keep it here" (the default, also Esc) keeps it. The app cannot see Outlook, so it never deletes by itself.
- Event details of a feed event show a link "Open Outlook" to the day of the event (`https://outlook.office.com/calendar/view/day/2026/12/21`); key `o`. Without an open event, `o` opens the shown day. The event itself cannot be linked: Outlook needs its own item id, which the feed does not have.

## Writing to Google and CalDAV

Events of Google and CalDAV calendars can be created, edited, dragged and deleted
in the app. Outlook and ICS stay read-only.

- **Which calendars.** Google: `accessRole` is `owner` or `writer` and the grant
  has a write scope. CalDAV: `current-user-privilege-set` holds `write`,
  `write-content`, `bind` or `all` (no privilege list = writable). The flag is
  stored per remote calendar and copied to the calendar row.
- **Google scope.** The app asks for `https://www.googleapis.com/auth/calendar`.
  A grant from before writing existed may be `calendar.readonly`. The server reads
  the scope from the token reply, or from `tokeninfo` when it is missing, and a
  403 "insufficient scopes" on a write marks the grant read-only. Such a source has
  `reconnect_to_edit: true`; the client shows "Reconnect to allow editing", which
  runs the normal OAuth flow and then retries the failed events.
- **Push path.** `/api/cal/sync` applies the change locally (field LWW as for
  local events) and queues it on the row: `push` = `create`, `update` or `delete`.
  A server loop (`cal/push.py`, every `CAL_PUSH_SEC` s, default 5, `0` = off)
  sends due rows. Creates use our own id so a retry cannot duplicate: Google event
  id = the client UUID without dashes (base32hex), POST, and 409 = already there
  (PATCH it, which also restores an event deleted earlier); CalDAV resource
  `<calendar>/<uuid>.ics` with UID = client UUID, PUT `If-None-Match: *`. The reply
  gives the provider ref (`remote`: Google `{id, etag, series}`, CalDAV
  `{uid, href, etag}`). If the row changed while the push was on the way, it
  stays queued.
- **Mirror vs. pending writes.** The mirror skips rows with `push` set: it neither
  overwrites nor deletes them. It matches provider events by `id`, then by
  `(calendar_id, ext_id)`, so a pushed event keeps the client id.
- **Conflicts.** Updates and deletes send the stored ETag (Google `If-Match` with
  the event `etag`, CalDAV `If-Match`). On 412 (or a changed CalDAV ETag) the newer
  side wins: the newest local field time against Google `updated` or CalDAV
  `LAST-MODIFIED`. Local newer = write again without `If-Match`. Remote newer =
  drop the local change and re-mirror the source.
- **Failures.** Network errors, 429 and 5xx retry with backoff (30 s doubling, at
  most 1 h, 8 tries). Any other error sets `push_error`; the event gets
  `sync_error` (text) and the client shows a "Not synced" mark. The local version
  stays. A new change to the event, or reconnecting the account, retries.
- **Moving a Google event.** A change of `calendar_id` is accepted when both
  calendars are Google calendars of the same source and the target is writable;
  anything else is rejected ("events can't be moved between calendars of different
  accounts"). The row changes calendar at once and `remote.from_cal` keeps the Google
  calendar the event still sits in. The push calls Google `events.move` from there
  (the event keeps its id), stores the reply, then writes the other edits to the new
  calendar. If the move fails, the event keeps its place in Google and shows the
  push error; a new change retries. A repeating event moves as a whole series: the
  change needs `scope: "all"` and is rejected for "one" or "following". CalDAV events
  do not move.
- **Moving to another account.** Every move that is not native (local to local, Google to Google of one
  account, above) is a copy plus a delete: the client sends one create in the target calendar with
  `move_from: <old id>` (a plain `calendar_id` change is still rejected). The server checks that the caller may
  change the original, that it is one event (no repeat, no series occurrence), has no guests and is not
  moving already. A local target exists at once, so the original is deleted in the same sync. For a Google or
  CalDAV target the original is deleted only when the push has created the copy there: `push._done` clears
  `move_from` and queues the delete of the original (or soft-deletes it, if local) in the same transaction
  as the provider reply. The create is idempotent (409 / If-None-Match), so a crash between the reply and
  `_done` only repeats the create; offline, the create and the move travel in one outbox change. If the
  create fails for good the original stays and the copy shows "Move not finished, the original is kept"
  (`sync_error`); the client shows the original again, and a new change to the copy or reconnecting retries
  the move. Deleting the copy first cancels the move. While a move waits, the client hides the original.
  Deletes sent to Google use `sendUpdates=none`, so guests are never mailed. There is no Undo for such a move.
  Copied: title, times, `tz`, location, notes, `reminder` and `reminder_via`. Google and CalDAV do not store
  `url` and `meeting_url`, so the client appends them to the notes there; a local copy keeps them.
- **Limits (v1).** Rejected in sync with a reason the client shows: new events in
  a remote calendar cannot repeat; one occurrence of a remote repeating series
  cannot be edited or dragged, only "delete all" (deletes the series); a repeating event
  (local, or of a remote series) and an event with guests cannot move to another
  account ("Repeating events can't move to another account", "Events with guests can't move to another
  account"; their calendar pills show only the native moves); an event of a read-only calendar cannot be
  moved at all (see "Copy to calendar" below). Attendees
  and meeting links are left as they are on the provider. `reminder` is only
  stored here (see below) and may be set on any event the caller can see.

## Reminders

Reuses the todo push system (`push_subs`, VAPID, `GET /api/push/key`, `POST /api/push/subscribe`;
the calendar app subscribes through the same endpoints). Code: `cal/reminders.py`.

- **Settings** (per user, server side, table `cal_reminder_settings`): `enabled` (default
  true), `lead_min` (default 10), `all_day_min` (minutes after midnight, default 540 = 09:00).
  Per calendar and user: `muted`.
- **Which reminder.** The event's `reminder` if set (`-1` = none), else `lead_min`. Reminders
  set in the app stay local; they are not written to Google or CalDAV, and reminders
  defined on the provider are not imported (the mirror does not read them).
- **When.** Timed: `lead` minutes before the start. All-day: at `all_day_min` on the event
  day in the event's `tz`, else `TODO_TZ`; an own value N of an all-day event fires N minutes
  earlier (1440 = 09:00 the day before). The default `lead_min` does not apply to all-day events.
- **Loop.** Every `CAL_REMIND_SEC` seconds (default 30, `0` = off) the server expands
  repeating series (honouring `repeat_until` and `exdates`, same wall time in `tz` across DST)
  and sends to every member who has reminders on, the calendar not muted and a device
  subscribed. A timed reminder is dropped once the start is more than 5 min past, an
  all-day one 3 h after its time. One push per (user, event, occurrence start), recorded in
  `cal_reminders_sent` (kept 3 days) so restarts do not resend.
- **Notification.** Title = event title; body e.g. `In 10 min · 12:00-13:00 · Room 4` or
  `Today, all day`; `url` = `/calendar/#event=<id>&date=<day>`, which the calendar service
  worker opens on click. A device that has notifications on in both the todo app and the
  calendar app (two service workers, two subscriptions) gets both.
- **API** (login required):
  - `GET /api/cal/reminders` returns `{enabled, lead_min, all_day_min}`.
  - `PUT /api/cal/reminders` takes any of those fields; 422 unless `lead_min` is 0..10080
    and `all_day_min` is 0..1439. Returns the new settings.
  - `POST /api/cal/reminders/test` pushes a test notification to the caller's devices and
    returns `{devices: n}`.

## `POST /api/cal/sync`

Same shape and rules as `/api/sync` (cursor = the shared server `rev`, per-field
last write wins via `field_ts`, client UUIDs, soft deletes, `rejected`).

Request `{ since, pull, changes:[{entity:"calendar"|"event"|"cal_view", id, ts, fields}] }`

- `calendar`: create (local calendars only: needs `name`; `kind` is forced to
  `local`, `writable` true, caller is owner; members are the caller and their owner chain, as for lists); change `name`, `color`,
  `deleted`.
- `cal_view`: the caller's own `hidden`, `my_color`, `muted` for calendar `id`.
- `event`: create needs `calendar_id`, `title`, `start`, `end`, `all_day`. The caller
  must be a member of a writable calendar. Moving to another calendar (`calendar_id`)
  needs membership of both, both writable. `move_from` (create only) replaces another event, see
  "Moving to another account".

Response `{ cursor, rejected, calendars:[...], events:[...], calendar_ids:[...],
users:[user,...] }`. `calendar_ids` lists every calendar the caller is a member of;
the client drops local calendars (and their events) not in it. When a member is
added, the server bumps the `rev` of the calendar and all its events, as for lists.

Adding a member bumps the calendar and all its events; removing one bumps only the calendar. A user who loses access to an event through a move to another calendar keeps a stale copy until the next `calendar_ids` pass.

Sharing (REST, like lists): `POST /api/cal/calendars/{id}/members` `{user_id}`,
`DELETE /api/cal/calendars/{id}/members/{user_id}` (removing yourself = leave).

## Client (`web/calendar/`)

- Own `index.html`, `manifest.webmanifest` (scope and id `/calendar/`), `sw.js`
  (scope `/calendar/`, cache prefix `cal-shell-`, its own `VERSION`), IndexedDB
  `calendar`. API calls go to `/api/...`. The todo service worker ignores
  `/calendar/`.
- **Login:** if the todo app on the same origin is logged in (IndexedDB `todo`,
  store `kv`, key `token`), the calendar reuses that token. Otherwise it shows its
  own login screen (same `/api/login`).
- **Views:** agenda (default on phones: scrolling list of days with event rows,
  like todo rows), day, 3-day, week (time grid with overlap layout, all-day row,
  now line, scrolls to working hours), month (dots/short titles; tap a day opens the
  day). Swipe left/right moves one period, the panel follows the finger. "Today"
  button. On laptops (mouse) the five views are a segmented control and there are
  arrows next to "Today" that move one period. On phones one button shows the current
  view with a chevron and opens a menu of the five views (the current one is
  marked); the menu opens upward with "Controls at the bottom", downward otherwise.
  Esc, a tap outside and the back gesture close it. Wide screens: sidebar with calendars (show/hide, colour, share).
- **Events:** tap → detail sheet (calendar, time, location, notes with links,
  attendees, open original). Tap empty slot or `+` → edit sheet: title, all-day,
  start/end, calendar picker (writable only), repeat (todo repeat chips + until),
  location, notes. Delete a repeating event: "This event" (adds an exdate) or
  "All events". Saving a repeating event asks for the scope: this event, following, or all.
- **Quick add** (key `q`, the + button): type "Dentist monday 5pm". Under the preview the calendar pills
  are the same as in the editor (not shown when there is only one calendar; on a phone they scroll
  sideways). **Up / Down** in the text field pick the previous / next calendar without typing (shown next
  to the pills on a laptop; like Up / Down in the todo app's suggestions). **Tab** goes on to the pills,
  where Left / Right or `h` / `l` move and Enter picks; a mouse click on a pill returns the focus to the
  text field on a laptop. Enter adds. The preview, the button ("Add" or "Open in Outlook") and "More" follow the pick.
- **Move or copy to another calendar.** The editor lists every calendar the event may go to (see "Moving to
  another account"). An event of a read-only calendar (ICS, Outlook) cannot move, since we cannot delete it
  there; its details have "Copy to calendar…", which opens the new-event form filled in (title, times,
  location, notes with the meeting link), with the usual default calendar but never the source. For a
  feed with "New events: Outlook" the original is deleted by the user in Outlook ("Open Outlook").
- **Drag in the time grid** (day, 3-day, week; timed events of writable calendars
  only). Drag on empty space to make a new event: a ghost block snaps to 15 minutes
  and the edit sheet opens with start and end filled in. Drag an event to move it
  across time and days, keeping its length; drag its bottom edge to change the end
  (at least 15 minutes). A move or resize saves on release and shows "Event moved" or
  "Event resized" with Undo; offline it goes through the normal change queue. A
  repeating event: a move shifts the whole series by the same time and days, a resize
  changes the length of every occurrence. All-day events, events that cross midnight,
  and events of read-only calendars cannot be dragged (tap still opens details).
  Moves stay inside the day (no crossing midnight); the end is always after the
  start. Mouse: press and move (cursors: grab, ns-resize on the bottom edge). Touch:
  press and hold about 0.4 s, then drag, so scrolling and the swipe keep working.
  The grid scrolls near its top and bottom edge while dragging; `Esc` cancels.
- **Zoom** (day, 3-day, week): the hour height goes from 20 px (whole day) to 160 px. Phone: pinch with two fingers on the grid; two-finger double tap resets. Laptop: `Ctrl` + wheel or trackpad pinch over the grid; `Ctrl+0` resets. The time under the fingers or pointer stays put, and the height is saved on this device (`cal-hour-h`).
- **Times** are shown in 24-hour form (`07:00`, `13:30`) in all views and sheets.
  The time fields of the edit sheet follow the browser setting.
- **Keys (laptop):** `←`/`→` or `h`/`l` previous/next, `t` today, `a` `d` `3` `w` `m`
  views, `n` new event, `q` quick add, `Up` / `Down` in quick add pick the calendar, `Esc` closes, `?` help.
- **Settings:** sources (connect Google/Outlook, add ICS/CalDAV, pick calendars,
  refresh, remove, status), first day of week, default view, show week numbers.
  One-hand options, per device, phones only: "Controls at the bottom" (bar and
  view menu move down, + sits above them) and "+ button on the left".
  Theme follows the system like the todo app.
