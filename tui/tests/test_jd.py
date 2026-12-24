"""`jd`: the screen rules on a hand-built download (area filter, Projects list, counts)."""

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
