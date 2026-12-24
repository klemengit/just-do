"""`jd`: the screen rules on a hand-built download (area filter, Projects list, counts)."""

import json
from datetime import date

import pytest

from justdo import tasks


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
    assert [v for v, _, _ in model(today_on=False).views()] == ["inbox", "next", "projects"]
    app = tasks.App.__new__(tasks.App)
    app.model, app.area = m, "work"
    assert app.counts() == {"inbox": 1, "today": 0, "next": 2, "projects": 1}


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
