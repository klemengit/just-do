"""The just-do terminal app."""

from __future__ import annotations

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import ContentSwitcher, DataTable, Footer, Input, Static

from . import store
from .api import Api, ApiError, Unauthorized
from .fmt import ago, big, left

SECTIONS = {1: "Approvals", 2: "Devices", 3: "Sign-ins"}
ADMIN_ONLY = {1, 3}
ROUTE_KEYS = {1: "approve", 2: "revoke"}

HELP = """\
1-3       go to a section (1 Approvals, 2 Devices, 3 Sign-ins)
h / l     previous / next section
j / k     move down / up in a list (also Up/Down)
Up/Down   move in a list         Tab  switch list (Sign-ins)
a / r     approve / reject the selected sign-in (Approvals)
x         revoke the selected device (Devices)
R         reload     L  sign in again     q  quit     Esc  close this help

Approvals and Sign-ins need an admin user; Devices shows all users to an admin, else your own.
Approvals checks the server every 5 seconds and jumps here when one arrives."""


def T(value) -> Text:
    """Plain text for a table cell, so brackets in user data are never read as markup."""
    return Text("-" if value in (None, "") else str(value))


class Confirm(ModalScreen[bool]):
    BINDINGS = [Binding("y", "answer(True)", "Yes"), Binding("n,escape", "answer(False)", "No")]

    def __init__(self, question: str):
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text(self.question), id="question")
            yield Static(Text("y = yes    n = no"), classes="hint")

    def action_answer(self, yes: bool) -> None:
        self.dismiss(yes)


class HelpScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q,question_mark", "close", "Close")]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text(HELP))

    def action_close(self) -> None:
        self.dismiss(None)


class Login(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, api: Api, server: str, note: str, username: str):
        super().__init__()
        self.api, self.server, self.note, self.username = api, server, note, username
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text(f"Sign in to {self.server}"), id="login-title")
            if self.note:
                yield Static(Text(self.note), id="login-note")
            yield Input(value=self.username, placeholder="username", id="user")
            yield Input(placeholder="password", password=True, id="pass")
            yield Static("", id="login-error")
            yield Static(Text("Enter = next / sign in    Esc = cancel"), classes="hint")

    def on_mount(self) -> None:
        self.query_one("#pass" if self.username else "#user", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "user":
            self.query_one("#pass", Input).focus()
        elif not self.busy:
            self.run_worker(self._attempt(), group="login", exclusive=True)

    async def _attempt(self) -> None:
        user = self.query_one("#user", Input).value.strip()
        pw = self.query_one("#pass", Input).value
        err = self.query_one("#login-error", Static)
        if not user or not pw:
            err.update(Text("Enter a username and a password.", style="red"))
            return
        self.busy = True
        err.update(Text("Signing in...", style="dim"))
        try:
            u = await self.api.login(user, pw)
        except ApiError as e:
            err.update(Text(e.message, style="red"))
            self.query_one("#pass", Input).value = ""
            self.query_one("#pass", Input).focus()
            self.busy = False
            return
        self.busy = False
        try:
            store.save_token(self.api.token or "", user)
        except OSError as e:
            self.app.notify(f"could not store the token: {e.strerror}", severity="warning")
        self.app.user = u  # type: ignore[attr-defined]
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class JustDo(App):
    TITLE = "just-do"
    CSS = """
    #tabs { height: 1; background: $boost; padding: 0 1; }
    #msg { height: 1; padding: 0 1; }
    #summary { height: 2; }
    .note { height: 1; padding: 0 1; color: $text-muted; }
    #big { height: 5; padding: 1 2 0 2; color: $success; text-style: bold; }
    #detail { height: 2; padding: 0 2; }
    #pending { height: 1fr; }
    #devices, #events { height: 1fr; }
    #days { height: 9; }
    ContentSwitcher { height: 1fr; }
    #dialog { width: 70; max-width: 95%; height: auto; padding: 1 2; border: thick $accent; background: $surface; }
    ModalScreen { align: center middle; }
    #login-error { height: 1; }
    .hint { color: $text-muted; margin-top: 1; }
    """
    BINDINGS = [
        Binding("1", "section(1)", "Approvals", show=False),
        Binding("2", "section(2)", "Devices", show=False),
        Binding("3", "section(3)", "Sign-ins", show=False),
        Binding("a", "approve", "Approve"),
        Binding("r", "reject", "Reject"),
        Binding("x", "revoke", "Revoke"),
        Binding("R", "reload", "Reload"),
        Binding("L", "login", "Sign in", show=False),
        Binding("h", "step(-1)", "Prev section", show=False),
        Binding("l", "step(1)", "Next section", show=False),
        Binding("j", "move(1)", "Down", show=False),
        Binding("k", "move(-1)", "Up", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, server: str, transport=None, poll: float = 5.0):
        super().__init__()
        self.server = server.rstrip("/")
        self.api = Api(server, transport=transport)
        self.poll = poll
        self.user: dict | None = None
        self.section = 2
        self.pending: list[dict] = []
        self._seen: set[str] | None = None
        self._login_open = False
        self._timers_on = False

    # ---- layout ---------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Static(id="tabs")
        with ContentSwitcher(initial="sec-2"):
            with Vertical(id="sec-1"):
                yield Static(id="big")
                yield Static(id="detail")
                yield DataTable(id="pending", cursor_type="row", zebra_stripes=True)
            with Vertical(id="sec-2"):
                yield Static(id="devices-note", classes="note")
                yield DataTable(id="devices", cursor_type="row", zebra_stripes=True)
            with Vertical(id="sec-3"):
                yield Static(id="summary", classes="note")
                yield DataTable(id="days", cursor_type="row", zebra_stripes=True)
                yield DataTable(id="events", cursor_type="row", zebra_stripes=True)
        yield Static(id="msg")
        yield Footer()

    def on_mount(self) -> None:
        self.q("#pending", DataTable).add_columns("User", "Code", "Device seen", "Named itself", "IP", "Left")
        self.q("#devices", DataTable).add_columns("User", "Device", "Route", "Last used", "Last IP", "")
        self.q("#days", DataTable).add_columns(
            "Day", "T ok", "T bad", "P wait", "P ok", "P no", "P bad", "404")
        self.q("#events", DataTable).add_columns("When", "Route", "Kind", "User", "IP")
        self.render_tabs()
        self.work(self._start(), group="start", exclusive=True)

    # ---- small helpers --------------------------------------------------
    def work(self, coro, group: str, exclusive: bool = True):
        async def guarded():
            try:
                await coro
            except NoMatches:
                pass  # the screen is closing

        return self.run_worker(guarded(), group=group, exclusive=exclusive)

    def q(self, selector, widget_type=None):
        """query_one on the main screen, so timers still work while a dialog is open."""
        return self.screen_stack[0].query_one(selector, widget_type) if widget_type else \
            self.screen_stack[0].query_one(selector)

    @property
    def is_admin(self) -> bool:
        return bool(self.user and self.user.get("is_admin"))

    def say(self, text: str = "", error: bool = False) -> None:
        self.q("#msg", Static).update(Text(text, style="bold red" if error else ""))

    def render_tabs(self) -> None:
        t = Text()
        for n, name in SECTIONS.items():
            off = self.user is not None and n in ADMIN_ONLY and not self.is_admin
            label = f" {n} {name}"
            if n == 1 and self.pending:
                label += f" ({len(self.pending)})"
            t.append(label + " ", style="dim strike" if off else ("reverse bold" if n == self.section else ""))
            t.append(" ")
        who = self.user.get("username") if self.user else "not signed in"
        t.append(f"  {who}", style="dim")
        self.q("#tabs", Static).update(t)

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        for sec, name in ROUTE_KEYS.items():
            if action == name:
                return self.section == sec
        if action == "reject":
            return self.section == 1
        if action == "login":
            return self.user is None
        return True

    # ---- sign-in --------------------------------------------------------
    async def _start(self) -> None:
        token = store.load_token()
        if not token:
            await self._login_prompt()
            return
        self.api.token = token
        ok, me = await self._try(self.api.me)
        if ok:
            self.user = me
            self._signed_in()

    async def _login_prompt(self, note: str = "") -> bool:
        if self._login_open:
            return False
        self._login_open = True
        try:
            ok = await self.push_screen_wait(Login(self.api, self.server, note, store.last_username()))
        finally:
            self._login_open = False
        if ok:
            self._signed_in()
        else:
            self.say("Not signed in. Press L to sign in.", error=True)
        return bool(ok)

    def _signed_in(self) -> None:
        self.say()
        self._seen = None
        self.pending = []
        self.show_section(1 if self.is_admin else 2)
        if not self._timers_on:
            self._timers_on = True
            self.set_interval(self.poll, self.poll_pending)
        self.poll_pending()


    async def _try(self, fn, *args):
        return await self._run(fn, args)

    async def _run(self, fn, args):
        """Run an API call. Returns (True, result), or (False, None) after showing the error inline."""
        try:
            return True, await fn(*args)
        except Unauthorized:
            store.clear_token()
            self.api.token = None
            self.user = None
            self.render_tabs()
            await self._login_prompt("Signed out. Enter your password again.")
            return False, None
        except ApiError as e:
            self.say(e.message, error=True)
            return False, None

    # ---- sections -------------------------------------------------------
    def show_section(self, n: int) -> None:
        if self.user and n in ADMIN_ONLY and not self.is_admin:
            self.say(f"{SECTIONS[n]} needs an admin user.", error=True)
            return
        self.section = n
        self.q(ContentSwitcher).current = f"sec-{n}"
        self.render_tabs()
        self.refresh_bindings()
        self.reload()
        table = {1: "#pending", 2: "#devices"}.get(n)
        if table:
            self.q(table, DataTable).focus()
        elif n == 3:
            self.q("#days", DataTable).focus()

    def action_section(self, n: int) -> None:
        self.show_section(n)

    def action_step(self, d: int) -> None:
        """Previous/next section (h/l), wrapping and skipping sections this user cannot open."""
        order = [n for n in sorted(SECTIONS) if not (self.user and n in ADMIN_ONLY and not self.is_admin)]
        i = order.index(self.section) if self.section in order else 0
        self.show_section(order[(i + d) % len(order)])

    def action_move(self, d: int) -> None:
        """j/k: move the cursor in the focused list."""
        t = self.focused
        if isinstance(t, DataTable):
            t.action_cursor_down() if d > 0 else t.action_cursor_up()

    def action_reload(self) -> None:
        if self.user is None:
            self.work(self._start(), group="start", exclusive=True)
            return
        self.reload()

    def reload(self) -> None:
        if self.user is None:
            self.say("Not signed in. Press L to sign in.", error=True)
            return
        job = {1: self.load_pending, 2: self.load_devices, 3: self.load_signins}.get(self.section)
        if job:
            self.say()
            self.work(job(), group=f"load{self.section}", exclusive=True)

    def action_login(self) -> None:
        self.work(self._login_prompt(), group="start", exclusive=True)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    @staticmethod
    def _key(table: DataTable) -> str | None:
        if table.row_count == 0:
            return None
        try:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        except Exception:
            return None

    def _fill(self, table: DataTable, rows: list[tuple[str, list[Text]]]) -> None:
        prev = self._key(table)
        table.clear()
        for key, cells in rows:
            table.add_row(*cells, key=key)
        if prev:
            try:
                table.move_cursor(row=table.get_row_index(prev))
            except Exception:
                pass

    # ---- 1 approvals ----------------------------------------------------
    def poll_pending(self) -> None:
        if self.is_admin:
            self.work(self.load_pending(poll=True), group="pending-poll", exclusive=True)

    async def load_pending(self, poll: bool = False) -> None:
        ok, rows = await self._try(self.api.pending)
        if not ok:
            return
        self.pending = rows
        ids = {p["id"] for p in rows}
        fresh = self._seen is not None and bool(ids - self._seen)
        self._seen = ids
        self._fill(self.q("#pending", DataTable), [
            (p["id"], [T(p.get("username")), Text(str(p.get("code") or "-"), style="bold"), T(p.get("ua")),
                       T(p.get("named")), T(p.get("ip")), T(left(p.get("expires_at")))]) for p in rows])
        self.show_pending_detail()
        self.render_tabs()
        if fresh:
            self.bell()
            if self.section != 1 and len(self.screen_stack) == 1:
                self.show_section(1)

    def selected_pending(self) -> dict | None:
        key = self._key(self.q("#pending", DataTable))
        return next((p for p in self.pending if p["id"] == key), None)

    def show_pending_detail(self) -> None:
        big_w, detail = self.q("#big", Static), self.q("#detail", Static)
        p = self.selected_pending()
        if not p:
            big_w.update(Text("No sign-ins waiting.", style="dim"))
            detail.update("")
            return
        big_w.update(Text(big(str(p.get("code") or ""))))
        named = p.get("named")
        d = Text()
        d.append(f"{p.get('username')}", style="bold")
        d.append(f" asks to sign in.  Device the server saw: {p.get('ua') or '-'}\n")
        d.append(f"It named itself: {named if named else '-'}   IP {p.get('ip') or '-'}   "
                 f"expires in {left(p.get('expires_at'))}")
        detail.update(d)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "pending":
            self.show_pending_detail()

    def action_approve(self) -> None:
        p = self.selected_pending()
        if not p:
            return
        self.work(self._decide(p, True), group="decide", exclusive=True)

    def action_reject(self) -> None:
        p = self.selected_pending()
        if p:
            self.work(self._decide(p, False), group="decide", exclusive=True)

    async def _decide(self, p: dict, approve: bool) -> None:
        if approve:
            q = f"Code {p.get('code')} matches the device ({p.get('ua') or '?'}, {p.get('username')})?"
            if not await self.push_screen_wait(Confirm("Code matches the device?\n\n" + q)):
                return
        ok, _ = await self._try((self.api.approve if approve else self.api.reject), p["id"])
        if ok:
            self.say(("Approved " if approve else "Rejected ") + str(p.get("username")))
            await self.load_pending()

    # ---- 2 devices ------------------------------------------------------
    async def load_devices(self) -> None:
        ok, rows = await self._try(self.api.devices, self.is_admin)
        if not ok:
            return
        rows = sorted(rows, key=lambda d: (str(d.get("username") or ""), -(d.get("last_used_at") or 0)))
        self._devices = {d["id"]: d for d in rows}
        who = "all users" if self.is_admin else "your devices"
        self.q("#devices-note", Static).update(Text(f"{len(rows)} devices ({who})"))
        self._fill(self.q("#devices", DataTable), [
            (d["id"], [T(d.get("username") or (self.user or {}).get("username")), T(d.get("label")),
                       Text(f"[{d.get('route') or '?'}]", style="green" if d.get("route") == "tailnet" else "yellow"),
                       T(ago(d.get("last_used_at"))), T(d.get("last_ip")),
                       Text("this device" if d.get("current") else "", style="dim")]) for d in rows])

    def action_revoke(self) -> None:
        key = self._key(self.q("#devices", DataTable))
        d = getattr(self, "_devices", {}).get(key or "")
        if d:
            self.work(self._revoke(d), group="decide", exclusive=True)

    async def _revoke(self, d: dict) -> None:
        extra = "\nThis is the device you are using now." if d.get("current") else ""
        q = f"Revoke {d.get('label')} ({d.get('username') or 'you'})?{extra}"
        if await self.push_screen_wait(Confirm(q)):
            ok, _ = await self._try(self.api.revoke_device, d["id"], self.is_admin)
            if ok:
                self.say(f"Revoked {d.get('label')}")
                await self.load_devices()

    # ---- 3 sign-in attempts ---------------------------------------------
    async def load_signins(self) -> None:
        ok, data = await self._try(self.api.signins)
        if not ok:
            return
        days = data.get("days") or []
        events = data.get("events") or []

        def n(day, route, *kinds):
            return sum((day.get(route) or {}).get(k, 0) for k in kinds)

        week = days[:7]
        tot = lambda route, *k: sum(n(d, route, *k) for d in week)  # noqa: E731
        self.q("#summary", Static).update(Text(
            f"Last 7 days: tailnet ok {tot('tailnet', 'ok')}, failed {tot('tailnet', 'fail', 'locked')}"
            f"\npublic waiting {tot('public', 'pending')}, approved {tot('public', 'approved')},"
            f" rejected {tot('public', 'rejected')}, failed {tot('public', 'fail', 'locked')},"
            f" 404s {sum(d.get('not_found', 0) for d in week)}"))
        self._fill(self.q("#days", DataTable), [
            (str(d.get("day")), [T(d.get("day")), T(n(d, "tailnet", "ok")), T(n(d, "tailnet", "fail", "locked")),
                                 T(n(d, "public", "pending")), T(n(d, "public", "approved")),
                                 T(n(d, "public", "rejected")), T(n(d, "public", "fail", "locked")),
                                 T(d.get("not_found", 0))]) for d in week])
        colour = {"fail": "red", "locked": "red", "ok": "green", "approved": "green", "rejected": "yellow"}
        self._fill(self.q("#events", DataTable), [
            (str(e.get("id")), [T(ago(e.get("at"))), T(e.get("route")), Text(str(e.get("kind")), style=colour.get(e.get("kind"), "")),
                                T(e.get("username")), T(e.get("ip"))]) for e in events[:100]])

    async def on_unmount(self) -> None:
        await self.api.aclose()
