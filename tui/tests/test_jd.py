"""`jd`: the screen rules on a hand-built download (area filter, Projects list, counts)."""

import json
import threading
from datetime import date, datetime, timezone

import pytest

from justdo import quickadd, tasks


def item(i, pos, lid="t", **kw):
    return {"id": i, "list_id": lid, "text": i, "position": pos, "created_at": pos, **kw}


def model(**me):
    return tasks.Model({
        "me": {"tasks_id": "t", "today_on": True, **me},
        "lists": [{"id": "t", "kind": "tasks", "name": "Tasks"}, {"id": "in", "kind": "tasks", "name": "Inbox"}],
        "items": [
            item("home", 2, kind="project", area="personal"),
            item("paper", 1, kind="project", area="work"),
            item("parked", 3, kind="project", area="work", state="later"),
            item("draft", 4, parent_id="paper"),
            item("paint", 5, parent_id="home", area="work", due="2000-01-01"),  # the project's area wins
            item("call", 6, area="work"),
            item("loose", 7),
            item("mail", 8, lid="in", area="personal"),
        ],
    })


def ids(m, view, area=""):
    return [i["id"] for i in m.view(view, area)]


def test_area_filter_and_step_inherits_project_area():
    m = model()
    assert ids(m, "next") == ["draft", "paint", "call", "loose"]
    assert ids(m, "next", "work") == ["draft", "call"]
    assert ids(m, "next", "personal") == ["paint"]
    assert ids(m, "today", "personal") == ["paint"]
    assert ids(m, "today", "work") == []


def test_inbox_is_not_filtered_and_removed_area_is_all():
    assert ids(model(), "inbox", "work") == ["mail"]
    assert ids(model(areas=[{"key": "x", "name": "X"}]), "next", "work") == ids(model(), "next")


def test_projects_and_counts():
    m = model(areas=None)
    assert ids(m, "projects") == ["paper", "home"]
    assert ids(m, "projects", "personal") == ["home"]
    assert [v for v, _, _ in model(today_on=False).views()] == ["inbox", "next", "projects", "lists"]
    app = tasks.App.__new__(tasks.App)
    app.model, app.area = m, "work"
    assert app.counts() == {"inbox": 1, "today": 0, "next": 2, "projects": 1, "lists": 0}


@pytest.mark.parametrize("text, due", [
    ("today", "2026-12-24"), ("tod", "2026-12-24"), ("Tomorrow", "2026-12-25"), ("tom", "2026-12-25"),
    ("fri", "2026-12-25"), ("thu", "2026-12-31"), ("next monday", "2026-12-28"), ("next week", "2026-12-28"),
    ("in 3 days", "2026-12-27"), ("in a week", "2026-12-31"),
    ("24.12", "2026-12-24"), ("25.12.", "2026-12-25"), ("5. 1.", "2027-01-05"), ("5/1", "2027-01-05"),
    ("1.2.2026", "2026-02-01"), ("2027-01-31", "2027-01-31"),
    ("", None), ("soon", None), ("31.4", None), ("2026-02-30", None), ("in 999999999 days", None),
])
def test_parse_due(text, due):
    assert tasks.parse_due(text, date(2026, 12, 24)) == due  # a Thursday


def test_move_targets():
    m = model()
    m.lists["shop"] = {"id": "shop", "kind": "shopping", "name": "Shop"}
    m.lists["team"] = {"id": "team", "kind": "tasks", "name": "Team", "members": [1, 2]}
    names = lambda i, area="": [(k, t) for k, t, _ in m.move_targets(m.items[i], area)]
    # a single task: open projects (not the parked one), then the other own task lists
    assert names("loose") == [("project", "paper"), ("project", "home"), ("list", "in")]
    assert names("loose", "personal") == [("project", "home"), ("list", "in")]
    # a step: not its own project, and "No project"
    assert names("draft") == [("project", "home"), ("none", ""), ("list", "in")]
    # a project cannot go into a project
    assert names("paper") == [("list", "in")]
    m.lists["in"]["members"], m.me["inbox_id"] = [1, 2], "in"  # a shared Inbox is still offered
    assert ("list", "in") in names("loose")


def test_move_fields():
    m = model()
    assert m.move_fields(m.items["loose"], "project", "paper", 100) == {"parent_id": "paper", "list_id": "t", "position": 1100}
    assert m.move_fields(m.items["mail"], "project", "home", 1) == {"parent_id": "home", "list_id": "t", "position": 1005}
    assert m.move_fields(m.items["draft"], "none", "", 100) == {"parent_id": None, "list_id": "t", "position": 100}
    assert m.move_fields(m.items["draft"], "list", "in", 100) == {"list_id": "in", "parent_id": None}
    assert m.move_fields(m.items["loose"], "list", "in", 100) == {"list_id": "in"}
    m.items["sub"] = item("sub", 9, lid="in", parent_id="mail")  # a subtask, not a project step, stays in its list
    assert m.move_fields(m.items["sub"], "none", "", 100) == {"parent_id": None, "position": 100}


@pytest.mark.parametrize("items, cls", [
    ([], "clear"), ([item("a", 1, lid="in")], "inbox"),
    ([item("a", 1, lid="in"), item("b", 2, due="2000-01-01")], "due"),
])
def test_bar_status(monkeypatch, capsys, items, cls):
    m = model()
    data = {"me": m.me, "lists": list(m.lists.values()), "items": items}
    monkeypatch.setattr(tasks, "load_cache", lambda: data)
    tasks.bar_status("", None)
    out = json.loads(capsys.readouterr().out)
    assert (out["text"], out["class"]) == ("\U000f0752", cls)


NOW = datetime(2026, 11, 16, 10, 30)  # Monday, as in web/tests/dates.test.mjs


# (text, phrase, due, local reminder time), taken from web/tests/dates.test.mjs
@pytest.mark.parametrize("text, phrase, due, at", [
    ("Call mum today", "today", "2026-11-16", None), ("Call mum Tomorrow At 9", "Tomorrow At 9", "2026-11-17", "09:00"),
    ("x monday", "monday", "2026-11-23", None), ("x wed", "wed", "2026-11-18", None),
    ("x next friday", "next friday", "2026-11-20", None), ("Meeting 14. jan 16:00", "14. jan 16:00", "2027-01-14", "16:00"),
    ("x in 3 days", "in 3 days", "2026-11-19", None), ("x in 14 hours", "in 14 hours", "2026-11-17", "00:30"),
    ("x next week", "next week", "2026-11-23", None), ("x 21st November", "21st November", "2026-11-21", None),
    ("x nov 21", "nov 21", "2026-11-21", None), ("x 3 nov", "3 nov", "2027-11-03", None),
    ("x 21.11.", "21.11.", "2026-11-21", None), ("x 21/11", "21/11", "2026-11-21", None),
    ("x at 9", "at 9", "2026-11-17", "09:00"), ("x noon", "noon", "2026-11-16", "12:00"),
    ("x at 5pm tomorrow", "at 5pm tomorrow", "2026-11-17", "17:00"), ("x tomorrow, 8:15", "tomorrow, 8:15", "2026-11-17", "08:15"),
    ("x tonight at 8", "tonight at 8", "2026-11-16", "20:00"), ("Pay rent on the 1st tomorrow", "tomorrow", "2026-11-17", None),
    ("Dentist tom 3pm", "tom 3pm", "2026-11-17", "15:00"), ("Dentist monday 5-6pm", "monday 5-6pm", "2026-11-23", "17:00"),
    ("x tomorrow 11-1pm", "tomorrow 11-1pm", "2026-11-17", "11:00"), ("x tomorrow from 5 to 6pm", "tomorrow from 5 to 6pm", "2026-11-17", "17:00"),
    ("x from 17-18", "from 17-18", "2026-11-16", "17:00"), ("x at 6", "at 6", "2026-11-16", "18:00"),
    ("x at 7", "at 7", "2026-11-17", "07:00"), ("x at 03", "at 03", "2026-11-17", "03:00"),
    ("x 3:30", "3:30", "2026-11-16", "15:30"), ("x 03:30", "03:30", "2026-11-17", "03:30"),
    ("x tomorrow 5-17", "tomorrow 5-17", "2026-11-17", "05:00"), ("Call tomorrow and friday", "tomorrow", "2026-11-17", None),
])
def test_find_date(text, phrase, due, at):
    m = quickadd.find_date(text, NOW)
    assert (m["phrase"], m["due"], m["remind"] and f"{m['remind']:%H:%M}") == (phrase, due, at)


@pytest.mark.parametrize("text", [
    "monogram", "sunny day", "meet at the pub", "at", "Buy 2 at the shop", "1.5 kg flour", "tomorrowland",
    "Satisfy the client", "v14.jan", "32 nov", "31.2.", "in 3 dayz", "x 25:00", "Call Tom", "Buy tomatoes",
    "Buy 2-3 items", "Read page 5-6", "Score 3-1", "Buy 2 to 3 items", "x in 999999999 days",
])
def test_no_date(text):
    assert quickadd.find_date(text, NOW) is None


@pytest.mark.parametrize("raw, text, fields", [
    ("call Bob tomorrow", "call Bob", {"due": "2026-11-17"}),
    ("Ask if friday works for them", "Ask if works for them", {"due": "2026-11-20"}),  # anywhere in the text
    ("  Pay   fri rent ", "Pay rent", {"due": "2026-11-20"}),
    ("tomorrow", "tomorrow", {"due": "2026-11-17"}),  # nothing left: the text is kept
    ("water plants every week", "water plants", {"repeat": "w:1", "due": "2026-11-16"}),
    ("gym every thu and monday", "gym", {"repeat": "w:1:mo,th", "due": "2026-11-16"}),
    ("bins every other week fri", "bins", {"repeat": "w:2", "due": "2026-11-20"}),
    ("read #Work paper #x @home", "read paper @home", {"tags": ["work", "x"]}),
    ("#only", "", {"tags": ["only"]}),
    ("plain  text", "plain text", {}),
])
def test_parse_text(raw, text, fields):
    assert quickadd.parse(raw, NOW) == (text, fields)


def test_parse_reminder_is_utc():
    text, fields = quickadd.parse("call at 5pm", NOW)
    at = datetime(2026, 11, 16, 17).astimezone(timezone.utc)
    assert (text, fields) == ("call", {"due": "2026-11-16", "remind_at": at.strftime("%Y-%m-%dT%H:%M:%SZ")})


def test_add_and_edit_send_the_parsed_fields(monkeypatch):
    app = tasks.App.__new__(tasks.App)
    app.model, app.project, app.server, app.token = model(), None, "", ""
    app.list_id = None
    app.lock = tasks.threading.Lock()
    sent, messages = [], []
    monkeypatch.setattr(tasks, "call", lambda s, t, method, path, body=None: sent.append((method, body)))
    app.write = lambda fn, ok: (fn(), messages.append(ok))
    app.prompt = lambda *a, **k: "call Bob 25.12.2099 at 5pm #a"
    app.add(None)
    body = sent[-1][1]
    assert (body["text"], body["due"], body["tags"]) == ("call Bob", "2099-12-25", ["a"]) and "remind_at" in body
    assert messages[-1] == "Added: call Bob · due Fri 2099-12-25 · remind 17:00 · #a"
    app.model.items["loose"]["tags"] = ["old"]
    app.edit_text(None, app.model.items["loose"], False)
    method, fields = sent[-1]
    assert method == "PATCH" and set(fields) == {"text", "due", "remind", "tags"} and fields["tags"] == ["old", "a"]
    assert app.model.items["loose"]["remind_at"] == fields["remind"] and "remind" not in app.model.items["loose"]


def test_wrap_and_row_moves():
    text = "one two three\nfour"
    rows = tasks.wrap(text, 8)
    assert [text[a:b] for a, b in rows] == ["one two ", "three", "four"]
    assert [b - a for a, b in tasks.wrap("x" * 9, 4)] == [4, 4, 1]
    assert tasks.row_move(text, 2, 8, "down") == 10
    assert tasks.row_move(text, 10, 8, "up") == 2
    assert tasks.row_move(text, 2, 8, "end") == 7  # not onto the next row
    assert tasks.row_move(text, 10, 8, "end") == 13 and tasks.row_move(text, 10, 8, "home") == 8
    assert tasks.row_move(text, 16, 8, "down") == 16


def test_parse_with_dropped_phrases():
    dropped = {"friday"}
    assert quickadd.parse("call Bob friday about invoice", NOW, dropped) == ("call Bob friday about invoice", {})
    assert dropped == {"friday"}  # kept while the phrase is in the text
    # a different phrase is found again, the dropped one stays in the text
    assert quickadd.parse("call Friday tomorrow", NOW, dropped) == ("call Friday", {"due": "2026-11-17"})
    assert quickadd.parse("call Bob", NOW, dropped) == ("call Bob", {}) and not dropped
    # a dropped repeat is not read again as a plain weekday
    assert quickadd.parse("gym every monday", NOW, {"every monday"}) == ("gym every monday", {})


def test_date_hint():
    at = datetime(2026, 11, 16, 9, 0)
    assert tasks.date_hint(*quickadd.detect("x friday at 9", at), at.date()) == [("due ", "Fri 20.11"), ("remind ", "9:00")]
    assert tasks.date_hint(*quickadd.detect("x 5.1.", at), at.date()) == [("due ", "Tue 5.1.2027")]
    assert tasks.date_hint(None, None, at.date()) == []


def test_area_is_not_set_on_a_step():
    app = tasks.App.__new__(tasks.App)
    app.model, app.msg = model(), ""
    app.edit_area(None, app.model.items["draft"])
    assert app.msg == "A step's area is its project's"


def test_messages_time_out_but_errors_stay(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(tasks.time, "monotonic", lambda: now[0])
    app = tasks.App.__new__(tasks.App)
    for text in ("Notes saved", tasks.Err("Not saved"), "Loading…"):
        app.msg = text
        assert not app.expire_msg()
        now[0] += tasks.MESSAGE_SECONDS
        expired = text == "Notes saved"
        assert app.expire_msg() == expired
        assert app.msg == ("" if expired else text)


def test_kept_lists_and_list_order():
    m = model()
    m.lists["shop"] = {"id": "shop", "kind": "shopping", "name": "Shop", "position": 5, "members": [1, 2]}
    m.lists["pack"] = {"id": "pack", "kind": "tasks", "name": "Packing", "position": 9, "pin_pos": 1}
    m.lists["ref"] = {"id": "ref", "kind": "tasks", "name": "Reference", "position": 7}
    assert [l["id"] for l in m.view("lists", "work")] == ["pack", "shop", "ref"]  # no Inbox, no Tasks

    def add(i, pos, lid="shop", **kw):
        m.items[i] = item(i, pos, lid=lid, **kw)

    add("nostore", 1)
    add("milk", 2, store="Spar, Lidl")
    add("bread", 3, store="Lidl")
    add("cake", 4, tags=["party"], store="Spar")
    add("gone", 5, done=True)
    add("sub", 6, parent_id="bread")
    assert [(g, i["id"]) for g, i in m.list_rows("shop")] == [
        ("#party", "cake"), ("Lidl", "milk"), ("Lidl", "bread"), ("Spar", "milk"), ("No store", "nostore")]
    add("wait", 1, lid="pack", state="waiting")
    add("socks", 2, lid="pack")
    add("later", 3, lid="pack", state="later")
    assert [(g, i["id"]) for g, i in m.list_rows("pack")] == [("", "socks"), ("", "wait")]
    assert ("list", "shop") not in [(k, t) for k, t, _ in m.move_targets(m.items["socks"])]


def test_parse_shopping():
    assert quickadd.parse_shopping("milk 2l tomorrow #Meal @hofer @lidl") == (
        "milk 2l tomorrow", {"tags": ["meal"], "store": "Hofer, Lidl"})
    assert quickadd.parse_shopping("@hofer") == ("", {})
    assert quickadd.parse_shopping("mail @ home") == ("mail @ home", {})


def test_open_project_of_task():
    app = tasks.App.__new__(tasks.App)
    app.model, app.area, app.msg, app.detail, app.ctx = model(), "", "", "draft", ""
    app.goto_project(app.model.items["draft"])
    assert (app.view, app.project, app.detail) == ("projects", "paper", None)
    app.goto_project(app.model.items["loose"])
    assert app.msg == "Not in a project"


@pytest.mark.parametrize("text, due, at", [
    ("fri", "2026-12-25", None), ("25.12", "2026-12-25", None), ("dec 26", "2026-12-26", None),
    ("fri 9:00", "2026-12-25", "25 9:00"), ("tomorrow 14", "2026-12-25", "25 14:00"),
    ("25.12 8:30", "2026-12-25", "25 8:30"), ("2026-12-25 9:00", "2026-12-25", "25 9:00"),
    ("tom at 9 pm", "2026-12-25", "25 21:00"), ("dec 26 14", "2026-12-26", "26 14:00"),
    ("15:00", "2026-12-24", "24 15:00"), ("9:00", "2026-12-25", "25 9:00"),  # 9:00 has passed, as on the web
])
def test_read_when(text, due, at):
    got_due, remind = tasks.read_when(text, datetime(2026, 12, 24, 12, 0))
    assert (got_due, remind and f"{remind.day} {remind.hour}:{remind.minute:02}") == (due, at)


@pytest.mark.parametrize("text", ["soon", "14", "call 9:00", "fri 25:00", "31.4 9:00"])
def test_read_when_rejects(text):
    assert tasks.read_when(text, datetime(2026, 12, 24, 12, 0)) is None


def test_edit_due_sends_time_and_keeps_or_clears_the_reminder():
    at = quickadd.utc_iso(datetime(2030, 5, 6, 9, 0))

    def typed(text, **kw):
        app = tasks.App.__new__(tasks.App)
        app.msg, sent, seen = "", [], {}
        app.patch = lambda item_id, fields, ok: sent.append(fields)

        def prompt(scr, label, initial="", read=None):
            seen["old"] = initial
            return initial if text == "=" else text

        app.prompt = prompt
        app.edit_due(None, {"id": "a", "text": "a", **kw})
        return seen["old"], sent

    both = {"due": "2030-05-06", "remind_at": at}
    assert typed("=", **both) == ("2030-05-06 9:00", [])
    assert typed("2030-05-07 10:00", **both)[1] == [
        {"due": "2030-05-07", "remind": quickadd.utc_iso(datetime(2030, 5, 7, 10, 0))}]
    assert typed("2030-05-07", **both)[1] == [{"due": "2030-05-07"}]
    assert typed("", **both)[1] == [{"due": None}]
    assert typed("", remind_at=at) == ("2030-05-06 9:00", [{"remind": None}])
    assert typed("", due="2030-05-06") == ("2030-05-06", [{"due": None}])
    assert typed("")[1] == []


def shop_model():
    m = tasks.Model({
        "me": {},
        "lists": [{"id": "s", "kind": "shopping", "name": "Shop"}, {"id": "o", "kind": "shopping", "name": "Other"}],
        "items": [item("milk", 1, "s"), item("bread", 2, "s"), item("nails", 3, "s", store="Obi, Hofer"),
                  item("eggs", 4, "s", store="hofer"), item("paint", 5, "o", store="Jub")],
        "bought": {"s": ["Lidl", "Lidl", "Lidl"]},
        "store_set": ["Spar", "lidl"],
    })
    return m


def test_store_choices_order():
    # this list by use (bought ones count), then other lists, then the rest of the store set
    assert shop_model().store_choices("s") == ["lidl", "Hofer", "Obi", "Jub", "Spar"]


def test_next_without_store_wraps():
    m = shop_model()
    order = ["nails", "milk", "eggs", "bread"]
    assert m.next_without_store(order, 1) == "bread"
    assert m.next_without_store(order, 3) == "milk"
    m.items["bread"]["store"] = "Spar"
    assert m.next_without_store(order, 1) is None


@pytest.mark.parametrize("start, choice, value", [
    ("milk", ("store", "Hofer", "Hofer"), "Hofer"),
    ("nails", ("toggle", "Obi", "Obi"), "Hofer"),
    ("nails", ("toggle", "Spar", "Spar"), "Obi, Hofer, Spar"),
    ("nails", ("none", "", "No store"), None),
])
def test_set_store_patches_and_moves_on(monkeypatch, start, choice, value):
    app = tasks.App.__new__(tasks.App)
    app.model, app.lock = shop_model(), threading.Lock()
    app.view, app.project, app.list_id, app.ctx, app.area, app.msg = "lists", None, "s", "", "", ""
    app.server, app.token = "x", "y"
    sent = []
    monkeypatch.setattr(tasks, "call", lambda *a: sent.append(a[2:]))
    app.write = lambda fn, ok: fn()
    app.pick = lambda *a, **k: choice
    app.cur = [r["id"] for r in app.rows()].index(start)
    app.set_store(None, app.model.items[start], advance=True)
    assert sent == [("PATCH", f"/api/items/{start}", {"store": value})]
    at = app.rows()[app.cur]["id"]
    assert at == ("bread" if start == "milk" else "milk" if value else "nails")
