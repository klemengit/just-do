"""`jd --notify`: which reminders are shown, the missed count and what is remembered (fake clock and notifier)."""

from datetime import datetime, timezone

from justdo import notify, tasks

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc).timestamp()


def iso(offset: float) -> str:
    return datetime.fromtimestamp(NOW + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def model(*items):
    return tasks.Model({
        "me": {"tasks_id": "t"},
        "lists": [{"id": "t", "kind": "tasks", "name": "Tasks"},
                  {"id": "s", "kind": "shopping", "name": "Shop", "members": [1, 2]}],
        "items": [{"list_id": "t", "text": i["id"], **i} for i in items],
    })


def run(m, state, now=NOW, starting=False):
    sent = []
    upcoming = notify.check(m, state, now, starting, lambda s, b: sent.append((s, b)))
    return sent, upcoming


def test_selection_and_next_time():
    m = model(
        {"id": "paper", "kind": "project", "name": "Paper"},
        {"id": "due", "parent_id": "paper", "remind_at": iso(0), "due": "2026-12-24"},
        {"id": "waiting", "state": "waiting", "remind_at": iso(-60)},
        {"id": "shared", "list_id": "s", "remind_at": iso(-30)},
        {"id": "later", "remind_at": iso(600)},
        {"id": "done", "done": True, "remind_at": iso(-10)},
        {"id": "gone", "list_id": "x", "remind_at": iso(-10)},
        {"id": "plain"},
    )
    sent, upcoming = run(m, {})
    assert sent == [("waiting", "Tasks"), ("shared", "Shop"), ("due", "Paper · due 24.12")]
    assert upcoming == NOW + 600


def test_notified_once_and_again_after_a_new_time():
    state = {}
    m = model({"id": "a", "remind_at": iso(0)})
    assert len(run(m, state)[0]) == 1
    assert run(m, state, NOW + 60)[0] == []
    m.items["a"]["remind_at"] = iso(120)
    assert run(m, state, NOW + 60)[0] == []
    assert len(run(m, state, NOW + 120)[0]) == 1


def test_missed_are_counted_at_start_only():
    m = model({"id": "old", "remind_at": iso(-3600)}, {"id": "older", "remind_at": iso(-90000)},
              {"id": "fresh", "remind_at": iso(-300)})
    state = {}
    assert run(m, state, starting=True)[0] == [("fresh", "Tasks"), ("2 missed reminders", "")]
    assert len(state) == 3
    assert run(m, state, starting=True)[0] == []
    assert [s for s, _ in run(m, {})[0]] == ["older", "old", "fresh"]  # while running, each one is shown


def test_state_is_kept_private_and_pruned(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    m = model({"id": "a", "remind_at": iso(0)})
    state = {("removed", iso(-1)): NOW}
    run(m, state)
    notify.save_state(state)
    assert notify.state_path().stat().st_mode & 0o777 == 0o600
    state = notify.load_state()
    assert len(state) == 2
    sent, _ = run(m, state, NOW + notify.KEEP + 1)
    assert sent == [] and list(state) == [("a", iso(0))]  # still set on the item: not forgotten


def test_dry_run_prints_and_remembers_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    data = {"lists": [{"id": "t", "name": "Tasks"}],
            "items": [{"id": "a", "list_id": "t", "text": "Call", "remind_at": "2000-01-01T00:00:00Z"}]}
    monkeypatch.setattr(notify, "fetch", lambda server: data)
    monkeypatch.setattr(tasks, "load_cache", lambda: None)
    notify.main("http://x", ["--once", "--dry-run"])
    assert capsys.readouterr().out == "1 missed reminder\n"
    assert not notify.state_path().exists()
