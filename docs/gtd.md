# How tasks work: states, Focus, subtasks, projects, Clarify, weekly review

This page describes what the app does for own work. The wire format is in
`docs/API.md`.

## What the app shows

- **Task**: one thing to do. It has a state and optional dates.
- **Project**: a goal with steps. The steps are tasks.
- **List**: a collection you keep or share (Shopping, Packing, ...). Lists are
  for sharing, not for sorting your own actions.

States are filters, never lists. Each user has a private list "Tasks" that
stores single tasks and projects. The app never shows it by name. Where a
target is needed it says "Single task" or "Not in a project".

Own work flows like this: capture in the Inbox, decide in Clarify, work from
Next (and Today, if you switched it on), check it in the weekly review.

## States

| State (UI name) | Stored as | Meaning |
|---|---|---|
| To do | `normal` | Default. |
| Waiting for | `waiting` | Blocked on someone. Optional `waiting_for` (free text) and a follow-up date in `state_date`. |
| Someday | `later`, no date | Out of sight. Seen in the review and under Next, tab Someday. |
| Later with a date | `later` + `state_date` | Comes back to To do on that date. The server sets `state` to `normal` and `due` to that date, at sync time or in the reminder loop. |

States are shared with list members.

## Keys to move around

- `g n`, `g w`, `g s`: Next, Waiting, Someday, from any screen (not while Next is off).
- `c` then a letter, on Next, Waiting or Someday: pick a context. `c a` is All; each context takes the first free
  letter of its name (accents ignored). The keys show on the buttons on a laptop. `g g` is still the first item.
- A row that names its project: click the name, or press `g p` on the row, to open the project with that task as
  the cursor. If the area switch would hide the project, it goes to All.

## Style

The user setting `style` is `gtd` (default) or `simple`, in Settings, Lists.
Simple is for people who only keep lists: the sidebar shows Inbox, Tasks (the
private Tasks list as one plain list), Projects and the lists; the phone bar
is Inbox, the pinned list, Tasks, Projects, Lists. The app opens on the pinned
list, or on Lists when none is pinned. Hidden: Next with Waiting and Someday,
Clarify, the weekly review, Focus, Today (whatever their settings say), the
Waiting and Later actions in menus, editor and keys, and the area switch. A
saved screen or link to a hidden screen opens the start screen. Nothing is
changed in the data; switching back to GTD shows everything again.

## Focus

Focus and Today are optional. Each is a per-user setting in Settings, Lists
(`focus_on` and `today_on`, both off until the user sets them, also for
existing users). Off, the app hides the screen, the `f` key, Focus in the menus
and the editor, the stars on rows and project cards, the Focus step of the
weekly review and Focus in Clarify. Stored Focus flags are kept: turning
Focus on brings them back. The server and MCP accept the `focus` field either
way.

Focus is a personal flag, separate from the state. Each user has their own
Focus set. In a shared list, one member's Focus does not show for the others.

- The limit is a setting (`focus_limit`, default 5, 0 = no limit) and counts
  all lists and areas. Over the limit, Focus is refused or the app asks which
  one to drop.
- A Waiting or Later task cannot be in Focus. Changing the state removes it.
  A done task leaves Focus.
- Focus on a project is the flag on the project item. Focus and Today show it
  as "Project → next action", so Focus moves on when a step is ticked off.
  Focus on a step puts its project in Focus and makes the step the next action.

Keys on a focused row: `f` Focus, `w` Waiting, `L` Later. The right-click
menu and the editor offer the same. The MCP `update` tool takes `state`,
`waiting_for`, `state_date` and `focus`; `items` can filter by state.

## Screens

Sidebar on a laptop. On a phone: bottom bar with Inbox, Today, Next, Projects
and Lists, plus one pinned list as a sixth slot. Today and Focus show only when
switched on (see Focus); without Today the bar is Inbox, Next, Projects, Lists.

| Screen | Shows |
|---|---|
| Inbox | Captured items not clarified yet. Button "Clarify (n)". |
| Today | Focus picks, tasks due or late, Waiting follow-ups due, Later tasks whose date is today. |
| Focus | All Focus tasks, grouped by list. |
| Next | Tabs **Next** (every To do single task and the next actions of each project), **Waiting** (with who and follow-up date) and **Someday** (tasks, steps and whole projects). Computed, not lists. |
| Projects | One card per project: name, goal, next action, progress. |
| Lists | The lists you keep or share, Reference (while there are notes), "New list", Search, Weekly review, Calendar, Trash, Settings. |

Without Today, tasks due today or late come first in Next, in a "Due" group
sorted by due date, from all task lists except the Inbox; every row shows its
due date. A Waiting follow-up that is due shows in red in the Waiting tab,
which sorts by follow-up date. A Later task with a date turns into To do with
a due date, so it shows in Next the same way. A saved screen or a link that
points at a switched-off Today or Focus opens Next.

Old links (`?list=waiting`, `#someday`, a saved last screen) open the matching
Next tab. "Next" shows single tasks of the Tasks list and the next actions of
every project, not items of other lists.

## Areas

Areas are a user setting (`areas: [{key, name}]`, default Work and Personal).
A switch at the top of the sidebar (All, then one button per area) filters
Today, Focus, Next, Projects, Reference and the Tasks list. It does not filter
the Inbox, other lists, Search or the weekly review. It is remembered per
device. A switch is hidden when there are no areas.

- An item or project has at most one area. A step follows its project.
- With an area picked, items without an area show only under All.
- A task added while an area is picked gets that area (not in shared lists).
- Set the area in Clarify, in the editor (chip, key `a`) or on the project.
- Removing an area leaves the key on its items; they show under All only.
  Adding the same name again brings them back.

## Contexts

Contexts are places where a task can be done (for example Office, Rateče, Home). They are a user setting
(`contexts: [{key, name}]`), empty until set in Settings > Contexts, where you add, rename, remove and reorder
them. With none, only the editor chip shows; in Simple style nothing does.

- An item has at most one context, a project step has its own. Set it in Clarify, in the editor (chip, key `c`) or
  in the right-click menu (Context, key `c`). The editor chip always shows; "New place…" there adds a place.
- On a laptop, an open row of choices in the editor (any chip) takes the number on a choice (0 = none), or
  `j` / `k` and Enter. Settings > Areas and Contexts save every change at once.
- The three tabs of Next have a row of chips: All, then one per place, each with the number of items the tab shows
  for it. A picked place shows its tasks plus the tasks with no context (they fit anywhere). The choice is kept per
  device, applies to all three tabs and combines with the area switch.
- Rows show a small place label, except on Next with a place picked. Today and Projects show the label, no filter.
- Removing a context leaves the key on its tasks; they show under All only.

## Suggestions while typing

While you type the text of a task (add box or task window), the unfinished word at the caret is matched against
your places, areas, projects, tags, lists and the states Waiting and Someday (for shopping lists: stores and
tags). Case and accents do not matter ("ratec" finds Rateče); a name matches when it starts with the word or one
of its words does. Up to 5 show in a row, the first highlighted. Tab takes the highlighted one, Up and Down move
the highlight, Esc hides the row for this word, a tap takes one. Enter never takes a suggestion: with none taken,
the text stays as written. Taking one removes the word from the text and sets the value, as its chip would; in
the add box it shows as a chip you can clear before adding. A picked list or project decides where the task
goes (a project makes it a step); the last pick wins. Suggestions need 2 letters, skip words inside a date or
repeat phrase and links, and only offer what the list and the style allow (Simple style: lists and tags).

An hour written without am/pm and without a leading zero (1 to 11: "at 3", "3:30", "from 3 to 5") is ambiguous.
1 to 6 mean the afternoon ("at 3" is 15:00), 7 to 11 stay as written ("at 9" is 09:00); "03:00", "at 03", 0 and
12 to 23 are literal. In a range the start hour decides and the end follows when it is ambiguous too. In task
lists, when the caret is right after such a phrase, one button shows the other reading ("03:00", kind "time");
Tab or a tap rewrites the phrase with that time in 24-hour form ("at 03:00"), Esc hides it, Enter ignores it.

## Projects and subtasks

A project is a top-level item with `kind: "project"`. It has `name`, `goal`
(what "done" looks like), `area` and `parallel`. Its steps are its subtasks
(`parent_id`), ordered by `position`. Only one level: a step has no steps.

- **In order** (`parallel: false`, default): the first To do step is the next
  action. **Any order**: every To do step is.
- A project with no next action is red on its card and in the review.
- A project can go to Someday or be marked done as a whole. Done with open
  steps asks whether to tick them too (in the review "Project done" ticks them).
- Moving a project to another list moves its steps. Deleting it deletes them
  (one Undo).
- Steps keep their own state and dates. A step with a date shows in Today with
  the project name. A project in Someday hides its steps too.
- Add a step from the project screen, the editor, the menu ("Add subtask") or
  MCP `add` with `parent`. Drag the grip to reorder; only `position` changes.
- A task of the Inbox or Tasks list that gets its first subtask becomes a
  project (on the server). In other lists it stays a plain task with plain
  subtasks (checklists, shopping). The app offers "Make it a project" (menu,
  key `A`, editor) instead.
- Move to project: a single task can become the last step of a project
  (menu, key `p`, the Project chip, the selection bar). The picker also has
  "+ New project..." and "Not in a project".
- The Projects screen has "+ New project" (name, goal, first step, area).

## Clarify

Clarify opens full screen from "Clarify (n)". It shows one Inbox item at a
time with a progress bar. Keys 1 to 7 pick "What is it?", Enter confirms and
goes on, Skip moves the item to the end. A line at the top tells what the
last decision did, with Undo.

1. Do it now (done in under 2 minutes) ticks the item off.
2. Task: text, state, area. Moves it to Tasks.
3. Part of a project: which project (or "+ New project..."), text, state.
   "Make it the project's next action" puts it first.
4. New project: name, goal, first next action, Focus, area. The item becomes
   the project.
5. Put in a list: any list except Inbox and Tasks.
6. Reference: a note, not a task. Normal list views hide `kind: "reference"`.
7. Trash.

An item that already has steps cannot become a step or a Reference.

### Suggestions

An Inbox item can carry a suggestion (`suggestion`, set with
`PUT /api/items/{id}/suggestion` or MCP `suggest`; fields in `docs/API.md`).
Clarify preselects the suggested choice and marks it "suggested", with the
reason when there is one. The user only confirms or changes it.

- When Clarify opens and an Inbox item has none, it sends
  `POST /api/agent/suggest`. The server passes it on to the chat service, if
  one is linked and waiting. Suggestions appear as they arrive. Without a chat
  service Clarify works without them.
- The route works on the private network only. On the public address it
  fails quietly; existing suggestions still sync.
- Only list members (REST or MCP) and the chat service bridge set a
  suggestion. `/api/sync` cannot. It can be set on an open top-level Inbox
  item only. The server clears it when the item leaves the Inbox.
- A suggestion is not a "touch" for the review.

## Weekly review

Settings: review day and time (`review_day`, default Friday; `review_time`,
default 14:00) and on/off. At that time the review opens the next time the app
is open. It can be dismissed or snoozed to tomorrow. Until it is done, a badge
says "Review due since Fri". Finishing stores `last_review_at` on the server,
so all devices know. The review is personal and covers all areas.

It is a full-screen sheet with numbered steps and a progress bar. Enter does
the main thing of a step, `u` or Backspace goes back.

1. **Inbox**: "Clarify now" opens Clarify over the review. When the Inbox is
   empty the review moves on.
2. **Projects**: one card per project that is not done or in Someday. Looks
   good, Open to edit (with "Back to the review"), Move to Someday, Project
   done. A project without a next action has a field to add one.
3. **Waiting**: every Waiting task and step. "Got it" ticks it off. "Chased"
   moves the follow-up date a week ahead.
4. **Someday**: projects ("Make active"), then tasks and steps ("Make it To
   do").
5. **Focus**: star up to the limit from the next actions. A star on a
   project's first next action puts the project in Focus.

**Catch-up**: if the last review was more than 21 days ago, a step comes
first. It lists single To do tasks untouched for 30 days, by list, with "Move
all to Someday" or "Keep all" per list. The Inbox, projects and Focus tasks
are left out.

## Lists wizard

The first time Clarify opens, a short wizard asks about every task list with
open items (except Inbox and Tasks): make it a project, give its items an area
(items move to Tasks), or keep it as a shared list. A personal list left empty
goes to Trash. The wizard can be opened again from Settings, Lists. Its
finish time is the user setting `lists_wizard_at`.

## Data

- Items live in lists, so sync and sharing do not change. `POST /api/me/tasks`
  creates the private "Tasks" list (idempotent). It cannot be deleted or
  shared.
- Item fields for this: `state`, `waiting_for`, `state_date`, `parent_id`,
  `kind` (`task`, `project`, `reference`), `name`, `goal`, `parallel`, `area`,
  `context`, `suggestion`.
- User settings: `focus_on`, `today_on`, `focus_limit`, `review_day`, `review_time`, `last_review_at`,
  `review_snoozed_until`, `areas`, `contexts`, `lists_wizard_at`.

## On a phone

- The bottom bar is hidden only while the on-screen keyboard is open. Sheets,
  Clarify and the review cover it.
- Row swipe (setting "Swipe on items"): swipe right = done, swipe left = a
  quick menu (Someday, Waiting for, Move to project, Date, Delete). The other
  mode swipes left to delete. Shopping lists always delete on a left swipe.
