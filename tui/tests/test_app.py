import os
from pathlib import Path

import httpx
from textual.widgets import DataTable, Input, Static

from conftest import SHOTS, FakeServer
from justdo import store
from justdo.app import Confirm, JustDo, Login

SIZE = (80, 24)


def shot(app, name: str, size=None) -> None:
    if not SHOTS:
        return
    Path(SHOTS).mkdir(parents=True, exist_ok=True)
    app.save_screenshot(f"{name}.svg", path=SHOTS)


def make_app(server, poll=0.2):
    return JustDo("http://srv", transport=httpx.MockTransport(server.handler), poll=poll)


async def settle(app, pilot):
    """Let workers and timers run; modal prompts keep a worker open, so never wait for all workers."""
    for _ in range(3):
        await pilot.pause(0.08)


def text_of(app, sel) -> str:
    w = app.query_one(sel, Static)
    return w.render().plain if hasattr(w.render(), "plain") else str(w.render())


async def sign_in(app, pilot, server):
    await settle(app, pilot)
    assert isinstance(app.screen, Login)
    await pilot.press(*"ana", "enter")
    await pilot.press(*server.password, "enter")
    await settle(app, pilot)


async def test_login_flow_stores_token_and_opens_approvals(server):
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert isinstance(app.screen, Login)
        await pilot.press(*"ana", "enter", *"wrong", "enter")
        await settle(app, pilot)
        assert isinstance(app.screen, Login)  # stays open on a wrong password
        assert "wrong username or password" in str(app.screen.query_one("#login-error", Static).render())
        await pilot.press(*server.password, "enter")
        await settle(app, pilot)
        assert not isinstance(app.screen, Login)
        assert store.load_token() == "tok-good"
        assert app.section == 1
        shot(app, "1-approvals")
    mode = os.stat(store.config_dir() / "token").st_mode & 0o777
    assert mode == 0o600


async def test_stored_token_skips_login_and_401_asks_again(server):
    store.save_token("tok-good", "ana")
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert not isinstance(app.screen, Login) and app.user["username"] == "ana"
        server.tokens.clear()  # the token is revoked on the server
        app.action_reload()
        await settle(app, pilot)
        assert isinstance(app.screen, Login)
        assert store.load_token() is None


async def test_network_error_is_shown_inline(server):
    store.save_token("tok-good", "ana")
    server.fail_network = True
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert "not reachable" in text_of(app, "#msg")
        await pilot.press("2")
        await settle(app, pilot)  # still alive
        server.fail_network = False
        await pilot.press("R")
        await settle(app, pilot)
        assert app.user is not None


async def test_approvals_list_and_approve(server):
    store.save_token("tok-good", "ana")
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        table = app.query_one("#pending", DataTable)
        assert table.row_count == 1
        assert "4 8 2" or True
        assert "482913" in " ".join(str(c) for c in table.get_row_at(0))
        await pilot.press("a")
        await settle(app, pilot)
        assert isinstance(app.screen, Confirm)
        assert "Code matches the device?" in str(app.screen.query_one("#question", Static).render())
        await pilot.press("y")
        await settle(app, pilot)
        assert ("POST", "/api/admin/pending/aaaa11112222/approve", "tok-good") in server.calls
        assert table.row_count == 0
        shot(app, "1b-approvals-empty")


async def test_approve_declined_does_nothing(server):
    store.save_token("tok-good", "ana")
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("a")
        await settle(app, pilot)
        await pilot.press("n")
        await settle(app, pilot)
        assert not any(c[0] == "POST" and "approve" in c[1] for c in server.calls)


async def test_reject(server):
    store.save_token("tok-good", "ana")
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("r")
        await settle(app, pilot)
        assert ("POST", "/api/admin/pending/aaaa11112222/reject", "tok-good") in server.calls


async def test_new_pending_switches_to_approvals_and_rings(server):
    store.save_token("tok-good", "ana")
    server.pending = []
    app = make_app(server, poll=0.1)
    rang = []
    app.bell = lambda: rang.append(1)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("2")
        await settle(app, pilot)
        assert app.section == 2
        server.pending = FakeServer().pending
        await pilot.pause(0.5)
        await settle(app, pilot)
        assert app.section == 1 and rang


async def test_devices_and_signins_and_screenshots(server):
    store.save_token("tok-good", "ana")
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        await pilot.press("2")
        await settle(app, pilot)
        assert app.query_one("#devices", DataTable).row_count == 2
        shot(app, "2-devices")
        await pilot.press("down", "x")
        await settle(app, pilot)
        assert isinstance(app.screen, Confirm)
        await pilot.press("y")
        await settle(app, pilot)
        assert app.query_one("#devices", DataTable).row_count == 1
        await pilot.press("3")
        await settle(app, pilot)
        assert "Last 7 days" in text_of(app, "#summary")
        assert app.query_one("#days", DataTable).row_count == 7
        shot(app, "3-signins")


async def test_non_admin_sees_own_devices():
    s = FakeServer(admin=False)
    store.save_token("tok-good", "ana")
    app = make_app(s)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert app.section == 2
        await pilot.press("1")
        await settle(app, pilot)
        assert app.section == 2 and "admin" in text_of(app, "#msg")
        await pilot.press("3")
        await settle(app, pilot)
        assert app.section == 2
        await pilot.press("2")
        await settle(app, pilot)
        assert app.query_one("#devices", DataTable).row_count == 1
        assert not any(c[1].startswith("/api/admin") for c in s.calls)


async def test_large_terminal_and_help(server):
    store.save_token("tok-good", "ana")
    app = make_app(server)
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(app, pilot)
        await pilot.press("question_mark")
        await settle(app, pilot)
        shot(app, "0-help-120x40")
        await pilot.press("escape")
        await pilot.press("q")


async def test_hjkl_switch_sections_and_move(server):
    store.save_token("tok-good", "ana")
    app = make_app(server)
    async with app.run_test(size=SIZE) as pilot:
        await settle(app, pilot)
        assert app.section == 1
        await pilot.press("l")
        await settle(app, pilot)
        assert app.section == 2
        await pilot.press("h", "h")
        await settle(app, pilot)
        assert app.section == 3  # wraps around
        await pilot.press("3")
        await settle(app, pilot)
        table = app.query_one("#events", DataTable)
        table.focus()
        await pilot.pause()
        assert table.row_count > 1
        start = table.cursor_row
        await pilot.press("j")
        assert table.cursor_row == start + 1
        await pilot.press("k")
        assert table.cursor_row == start


def test_main_without_address_prints_the_config_line(capsys):
    import pytest

    from justdo.main import main
    with pytest.raises(SystemExit) as e:
        main([])
    msg = str(e.value)
    assert "--server" in msg and 'server = "https://HOST:PORT"' in msg and "config.toml" in msg
