"""End-to-end test of the PWA against a running server.

Running the e2e tests
---------------------
1. Start a server on a fresh database (the checks create lists and items)::

       T=$(mktemp -d); cd server
       uv run python -c "from todo_server import db; p='$T/t.db'; db.init_db(p); c=db.connect(p); db.add_user(c,'ana','pw-ana',None); db.add_user(c,'bor','pw-bor',None); c.commit()"
       cp -r ../web $T/web
       TODO_DEFAULT_STORES="dm,Lidl,Hofer,Spar,Mercator" TODO_DB=$T/t.db TODO_PORT=8896 TODO_WEB_DIR=$T/web TODO_SMTP_HOST=127.0.0.1 TODO_SMTP_PORT=1 uv run todo-server &

   The server serves a copy of web/, because the "Update app" check edits
   todo/sw.js; give that copy to the tests with --web-dir. TODO_SMTP_HOST only
   makes the server offer email reminders (nothing listens there, no mail is sent).

2. Run the tests (second user is for the "two users" checks)::

       uv run --with playwright --with httpx python web/tests/e2e.py \
           --base http://127.0.0.1:8896 --web-dir $T/web --user ana --password pw-ana --user2 bor --password2 pw-bor

   While working, run only some checks with ``--only PATTERN`` (repeatable,
   case-insensitive part of the check name), e.g. ``--only "typed date"``.
   The first 4 checks (login, add item, create shopping list, fresh device)
   always run, because the others need them. Many checks also need the state
   of earlier ones (a list, items, stores); those cannot run alone, add the
   earlier checks with more ``--only``. Checks that failed when run alone:
   "list menu: unpin", "tick done", "clear reminder", the three "tasks:" date
   and Remind checks after "tasks chips: type", "repeating task", "sheet: typed
   date", both "sheet: store picker" checks, "move item to another list",
   "two users: B gains". Skipped checks are counted at the end.
   Use ``--keep-going`` to continue after a failure; later failures are then
   often follow-ups of the first (for example a dialog left open).
   Every action times out after 5 s; give a call an explicit timeout if it
   needs longer. Do one full run at the end, on a fresh database.

One-time browser install: uv run --with playwright playwright install chromium
"""

import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import time
import uuid

from pathlib import Path

import httpx
from playwright.sync_api import Error as PWError, expect, sync_playwright

RESULTS: list[tuple[str, bool, str]] = []

# Holds a readwrite transaction on the items store for `ms`, as a sync that merges a large pull does.
HOLD_DB = """(ms) => new Promise((ok) => {
  const r = indexedDB.open('todo');
  r.onsuccess = () => {
    const s = r.result.transaction(['items', 'outbox'], 'readwrite').objectStore('items');
    const end = Date.now() + ms;
    let n = 0;
    const spin = () => { if (Date.now() < end) s.get('hold-' + n++).onsuccess = spin; };
    spin();
    ok();
  };
})"""

# Stored items with text `t`, and the item ids in the outbox for it.
STORED = """(t) => new Promise((ok) => {
  const r = indexedDB.open('todo');
  r.onsuccess = () => {
    const tx = r.result.transaction(['items', 'outbox']);
    const a = tx.objectStore('items').getAll(), b = tx.objectStore('outbox').getAll();
    tx.oncomplete = () => ok({ items: a.result.filter((i) => i.text === t).map((i) => i.id),
                               outbox: [...new Set(b.result.filter((c) => c.fields.text === t).map((c) => c.id))] });
  };
})"""


OLD_PREFS = '{swipe: "tick", pills: true, strip: false}'


ONLY: list[str] = []  # --only patterns (lower case)
KEEP_GOING = False
AFTER_FAIL = []  # callbacks that put the page back in a neutral state after a failed check
SKIPPED: list[str] = []
TIMES: list[tuple[str, float]] = []
SETUP_CHECKS = 4  # the first checks log in and create the lists the later ones use; always run
TIMEOUT_MS = 5000


def fast(ctx):
    """Fail fast: short default timeout for every action on this browser context."""
    ctx.set_default_timeout(TIMEOUT_MS)
    return ctx


def safe_reload(page):
    """Reload; a service-worker update can abort the first try."""
    for n in range(3):
        try:
            page.reload()
            return
        except Exception:  # noqa: BLE001
            if n == 2:
                raise
            page.wait_for_timeout(1000)


def check(name, fn):
    if ONLY and len(RESULTS) + len(SKIPPED) >= SETUP_CHECKS and not any(o in name.lower() for o in ONLY):
        SKIPPED.append(name)
        return
    t0 = time.time()
    try:
        fn()
        dt = time.time() - t0
        TIMES.append((name, dt))
        RESULTS.append((name, True, ""))
        print(f"PASS  {name}  ({dt:.1f} s)")
    except Exception as e:  # noqa: BLE001
        dt = time.time() - t0
        TIMES.append((name, dt))
        RESULTS.append((name, False, str(e).splitlines()[0] if str(e) else repr(e)))
        print(f"FAIL  {name}: {e}  ({dt:.1f} s)")
        if os.environ.get("E2E_TB"):
            import traceback
            traceback.print_exc()
        if not KEEP_GOING:
            raise
        for f in AFTER_FAIL:
            try:
                f()
            except Exception as e2:  # noqa: BLE001
                print(f"      (reset after failure failed: {e2})")


class Api:
    def __init__(self, base, user, password):
        self.c = httpx.Client(base_url=base, timeout=10)
        r = self.c.post("/api/login", json={"username": user, "password": password, "device": "e2e"})
        r.raise_for_status()
        self.c.headers["Authorization"] = f"Bearer {r.json()['token']}"

    def items(self):
        for _ in range(5):  # tolerate transient server 5xx
            r = self.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []})
            if r.status_code < 500:
                break
            time.sleep(0.3)
        r.raise_for_status()
        return r.json()["items"]

    def stores(self):
        return self.c.get("/api/store-set").json()

    def set_stores(self, stores):
        self.c.put("/api/store-set", json={"stores": stores}).raise_for_status()

    def item(self, text):
        return next((i for i in self.items() if i["text"] == text and not i["deleted"]), None)


def wait_for(fn, timeout=15, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for {what}")


def login(page, base, user, password):
    page.goto(base)
    page.fill("#login-form input[name=username]", user)
    page.fill("#login-form input[name=password]", password)
    page.click("#login-form button[type=submit]")
    expect(page.locator("#app")).to_be_visible()
    expect(page.locator("#list-name")).not_to_have_text("Lists", timeout=10000)


def blur_all(page):
    """Leave the add field: blur, and close the quick-add window if it is open."""
    page.evaluate("document.activeElement?.blur(); document.getElementById('dlg-quick')?.close()")


def open_add(page):
    """Open the add field the way a desktop user does (the "+ Add item" button); no-op where it is always shown."""
    inp = page.locator("#add-input")
    if not inp.is_visible():
        page.click("#add-open")
        expect(inp).to_be_focused()


def fill_add(page, text):
    open_add(page)
    page.fill("#add-input", text)


def submit_add(page):
    """Press Enter in the add field, then close the quick-add window (desktop) so the page is clickable."""
    page.press("#add-input", "Enter")
    page.evaluate("document.getElementById('dlg-quick')?.close()")


def add(page, text, keep_open=False):
    """Add an item. On desktop the quick-add window is closed again afterwards unless keep_open."""
    fill_add(page, text)
    page.press("#add-input", "Enter")
    expect(page.locator(".row .t", has_text=text).first).to_be_visible()
    expect(page.locator("#add-input")).to_have_value("")
    expect(page.locator("#add-input")).to_be_focused()
    if not keep_open:
        page.evaluate("document.getElementById('dlg-quick')?.close()")


def row(page, text):
    return page.locator(".row", has=page.locator(".t", has_text=text)).first


def sheet_armed(page):
    """The edit sheet arms its tap-to-edit and settles focus in its first frame; a tap or a check before that is not a user's."""
    page.evaluate("new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))")


def body_box(page, text):
    """Bounding box of a row's text button. A sync can re-draw the rows just then (the old element has no box), so ask again."""
    box = wait_for(lambda: row(page, text).locator(".body").bounding_box(), timeout=5, what=f"a box for the row {text!r}")
    return box


def synced(page, text):
    expect(row(page, text)).not_to_have_class("row pending", timeout=10000)
    expect(row(page, text)).to_have_class("row")


# Rows whose centre is not hit-testable (elementFromPoint lands outside the row).
HITJS = """() => [...document.querySelectorAll('#items .row')].filter((r) => {
  const b = r.getBoundingClientRect(), y = b.top + b.height / 2;
  // Rows whose middle is behind the bottom dock are covered on purpose.
  const floor = document.querySelector('.dock')?.getBoundingClientRect().top ?? innerHeight;
  if (!b.height || y <= 0 || y >= floor) return false;
  const e = document.elementFromPoint(b.left + b.width / 2, y);
  return !(e && r.contains(e));
}).map((r) => r.textContent.trim().slice(0, 20))"""


def open_menu(page):
    blur_all(page)
    page.click("#settings-btn")
    expect(page.locator("#dlg-lists")).to_be_visible()


def esc_all(page):
    """Escape until no dialog is left open (a sub-view needs one press, the menu below another)."""
    for _ in range(4):
        if not page.evaluate("!!document.querySelector('dialog[open]')"):
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(60)


def history_settled(page):
    """Wait for a closed menu layer to give its history entry back; a reload or a new layer before that collides with it."""
    # polled with evaluate: wait_for_function(string) needs eval, which the page's CSP (no 'unsafe-eval') refuses
    wait_for(lambda: page.evaluate("!document.querySelector('dialog[open]') && !history.state?.layer"), what="menu layer closed")


def open_list(page, name):
    open_menu(page)
    page.locator("#dlg-lists .menu-li", has=page.locator(".name", has_text=name)).first.locator(".menu-btn").click()
    expect(page.locator("#dlg-lists")).not_to_be_visible()
    expect(page.locator("#list-name")).to_have_text(name)


def touch_drag(page, cdp, x, y0, dy, steps=8, dx=0):
    """Finger down at (x, y0), move by (dx, dy), lift."""
    pt = lambda xx, yy: [{"x": xx, "y": yy}]
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pt(x, y0)})
    for i in range(1, steps + 1):
        cdp.send("Input.dispatchTouchEvent",
                 {"type": "touchMove", "touchPoints": pt(x + dx * i / steps, y0 + dy * i / steps)})
        page.wait_for_timeout(16)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--user2")
    ap.add_argument("--password2")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--only", action="append", default=[], metavar="PATTERN",
                    help="run only checks whose name contains PATTERN (case-insensitive, repeatable)")
    ap.add_argument("--keep-going", action="store_true", help="continue after a failed check")
    ap.add_argument("--web-dir", default=os.environ.get("TODO_WEB_DIR") or str(Path(__file__).resolve().parent.parent),
                    help="web directory the server serves; the Update app check edits todo/sw.js in it "
                         "(default: $TODO_WEB_DIR, else this repo's web/)")
    a = ap.parse_args()
    ONLY[:] = [o.lower() for o in a.only]
    global KEEP_GOING
    KEEP_GOING = a.keep_going
    expect.set_options(timeout=TIMEOUT_MS)
    root = a.base.rstrip("/") + "/"
    base = root + "todo/"  # Todo app
    tag = uuid.uuid4().hex[:6]
    api = Api(a.base, a.user, a.password)
    # The weekly review opens by itself when it is due, which would cover every other check: off for both users;
    # the review checks near the end turn it on for ana.
    api.c.patch("/api/me", json={"review_enabled": False}).raise_for_status()
    if a.user2:
        Api(a.base, a.user2, a.password2).c.patch("/api/me", json={"review_enabled": False}).raise_for_status()
    # Focus and Today are off by default; the checks below use them, the "pure GTD" checks turn them off and on again.
    api.c.patch("/api/me", json={"focus_on": True, "today_on": True}).raise_for_status()
    if a.user2:
        Api(a.base, a.user2, a.password2).c.patch("/api/me", json={"focus_on": True, "today_on": True}).raise_for_status()
    shop = f"Shop {tag}"

    with sync_playwright() as p, tempfile.TemporaryDirectory() as profile:
        ctx = fast(p.chromium.launch_persistent_context(profile, headless=not a.headed, viewport={"width": 390, "height": 844}))
        page = ctx.new_page()

        def reset_page():
            # A failed check can leave a sheet open or test settings set; both break the checks after it.
            # `page` is read when this runs, so it follows the reassignment below.
            page.evaluate("document.querySelectorAll('dialog[open]').forEach(d => d.close()); localStorage.removeItem('todo-prefs')")
            safe_reload(page)  # closing a menu layer also goes back in history, which can abort the first try

        AFTER_FAIL.append(reset_page)
        try:
            check("login", lambda: login(page, base, a.user, a.password))

            def add_task():
                text = f"task {tag}"
                add(page, text)
                synced(page, text)
                assert wait_for(lambda: api.item(text), what="task on server")

            check("add item (Inbox), reaches server", add_task)

            def create_shop():
                open_menu(page)
                page.click("#dlg-lists [data-act=new-list]")
                page.fill("#new-list input[name=name]", shop)
                page.click("#new-list [data-kind=shopping]")
                page.click("#new-list button[type=submit]")
                expect(page.locator("#list-name")).to_have_text(shop)
                expect(page.locator("#chips")).to_be_attached()

            check("create shopping list", create_shop)

            def fresh_defaults():
                expect(page.locator("#strip")).to_have_count(0)  # the list strip, pills and dots are gone
                expect(page.locator("#pills")).to_have_count(0)
                expect(page.locator("#dots")).to_have_count(0)
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                page.click("#dlg-sub [data-page=items]")
                expect(page.locator("#dlg-sub [data-pref=swipe] [data-v=menu]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#dlg-sub [data-pref=swipe] [data-v=lists]")).to_have_count(0)
                page.click("#dlg-sub .back")
                page.click("#dlg-sub [data-page=lists]")
                for k in ("strip", "pills", "waiting", "someday"):
                    expect(page.locator(f"#dlg-sub [data-pref={k}]")).to_have_count(0)
                esc_all(page)
                # the remaining checks run with older prefs (legacy keys must not break anything)
                page.evaluate(f"localStorage.setItem('todo-prefs', JSON.stringify({OLD_PREFS}))")
                safe_reload(page)
                expect(page.locator("#list-name")).to_have_text(shop)
                page.wait_for_timeout(500)
                blur_all(page)
                expect(page.locator("#strip")).to_have_count(0)

            check("fresh device: swipe quick menu is the default; no strip, pills or dots; old prefs are ignored", fresh_defaults)

            def menu_switch():
                names = page.locator("#dlg-lists .menu-li .name").all_inner_texts() if (open_menu(page) or True) else []
                assert shop in names and "Inbox" in names, names
                assert page.evaluate("document.activeElement.id") == "dlg-lists", "no row focused after opening a sheet"
                page.keyboard.press("Escape")
                open_list(page, "Inbox")
                open_list(page, shop)

            check("avatar opens menu, tapping a list switches and closes", menu_switch)

            def lists_tab_switch():
                blur_all(page)
                tabs = page.locator("#tabs")
                expect(tabs.locator(".tab-t")).to_have_text(["Inbox", "Today", "Next", "Projects", "Lists"])
                expect(tabs.locator("[data-tab=lists]")).to_have_class(re.compile(r"\bon\b"))  # a kept list is open: Lists is lit
                tabs.locator("[data-tab=lists]").click()
                expect(page.locator("#list-name")).to_have_text("Lists")
                scr = page.locator("#items .lists-screen")
                expect(scr).to_be_visible()
                names = scr.locator(".menu-li .name").all_inner_texts()
                assert shop in names and "Inbox" not in names and "Tasks" not in names, names
                for q in ("[data-act=search]", "[data-act=calendar]", "[data-act=settings]", "[data-act=trash]", "[data-act=new-list]", "#sync-now"):
                    expect(scr.locator(q)).to_be_visible()
                scr.locator(".menu-li", has=page.locator(".name", has_text=shop)).first.locator(".menu-btn").click()
                expect(page.locator("#list-name")).to_have_text(shop)
                tabs.locator("[data-tab=inbox]").click()
                expect(page.locator("#list-name")).to_have_text("Inbox")
                open_list(page, shop)

            check("Lists tab: opens the Lists screen with kept lists and the menu entries; a row opens the list", lists_tab_switch)

            def chips_while_typing():
                blur_all(page)
                expect(page.locator("#tabs")).to_be_visible()
                expect(page.locator("#chips")).to_be_hidden()
                open_add(page)
                expect(page.locator("#chips")).to_be_hidden()  # empty box: no store chips
                fill_add(page, "x")
                expect(page.locator("#chips .chip[data-store=Lidl]")).to_be_visible()
                fill_add(page, "")
                expect(page.locator("#chips")).to_be_hidden()
                blur_all(page)

            check("store chips show while typing on a shopping list", chips_while_typing)

            def bar_and_keyboard():
                tabs = page.locator("#tabs")
                size = page.viewport_size
                kb = {"width": size["width"], "height": size["height"] - 320}  # the page shrinks when the on-screen keyboard opens
                try:
                    open_add(page)
                    fill_add(page, "x")
                    expect(tabs).to_be_visible()  # focus and text alone do not hide it
                    page.set_viewport_size(kb)
                    expect(tabs).to_be_hidden()
                    page.set_viewport_size(size)  # keyboard closed, the field still has focus and text
                    expect(page.locator("#add-input")).to_be_focused()
                    expect(tabs).to_be_visible()
                    page.set_viewport_size(kb)
                    expect(tabs).to_be_hidden()
                    page.set_viewport_size({"width": size["height"], "height": 200})  # turned with the keyboard open
                    expect(tabs).to_be_hidden()
                    page.set_viewport_size(size)
                    expect(tabs).to_be_visible()
                    page.set_viewport_size({"width": size["width"], "height": size["height"] - 60})  # only the address bar
                    expect(tabs).to_be_visible()
                finally:
                    page.set_viewport_size(size)
                    fill_add(page, "")
                    blur_all(page)
                expect(tabs).to_be_visible()

            check("bottom bar: always there, hidden only while the on-screen keyboard is open", bar_and_keyboard)

            def swipe_no_switch():
                box = page.locator("#top").bounding_box()
                y = box["y"] + box["height"] / 2

                def swipe(dx, dy=0):
                    x = 195
                    page.mouse.move(x, y)
                    page.mouse.down()
                    page.mouse.move(x + dx / 2, y + dy / 2, steps=4)
                    page.mouse.move(x + dx, y + dy, steps=4)
                    page.mouse.up()
                    if page.locator("#dlg-lists").evaluate("e => e.open"):  # a swipe over the title also clicks it
                        page.keyboard.press("Escape")

                for dx in (-150, 150):
                    swipe(dx)
                    expect(page.locator("#list-name")).to_have_text(shop)
                area = page.locator("#items").bounding_box()
                page.mouse.move(195, area["y"] + 6)
                page.mouse.down()
                page.mouse.move(40, area["y"] + 6, steps=6)
                page.mouse.up()
                expect(page.locator("#list-name")).to_have_text(shop)

            check("a sideways swipe no longer switches list", swipe_no_switch)

            def touch_checks():
                tctx = fast(p.chromium.launch_persistent_context(
                    tempfile.mkdtemp(), headless=not a.headed, viewport={"width": 390, "height": 844},
                    has_touch=True, is_mobile=True))
                try:
                    tp = tctx.new_page()
                    login(tp, base, a.user, a.password)
                    cdp = tctx.new_cdp_session(tp)
                    syncs = []
                    tp.on("request", lambda r: syncs.append(r.url) if r.url.endswith("/api/sync") else None)
                    tp.wait_for_timeout(1500)  # let the boot sync finish

                    # a mostly horizontal pull does nothing
                    syncs.clear()
                    touch_drag(tp, cdp, 200, 300, 40, dx=150)
                    tp.wait_for_timeout(800)
                    expect(tp.locator(".ptr:not(.up)")).to_be_hidden()  # (the list switch itself may sync)
                    tp.wait_for_timeout(1500)
                    # a short pull does nothing
                    syncs.clear()
                    touch_drag(tp, cdp, 200, 300, 40)
                    tp.wait_for_timeout(800)
                    assert not syncs, "short pull synced"
                    # a long pull syncs
                    touch_drag(tp, cdp, 200, 300, 160)
                    tp.wait_for_timeout(1500)
                    assert syncs, "no sync request after pull"

                    # pull up at the end of the list opens the menu; a short pull and a pull on the dock do not
                    touch_drag(tp, cdp, 200, 500, -30)
                    tp.wait_for_timeout(500)
                    expect(tp.locator("#dlg-lists")).not_to_be_visible()
                    dock_y = tp.locator("#add-form").bounding_box()["y"]
                    touch_drag(tp, cdp, 200, dock_y + 20, -160)
                    tp.wait_for_timeout(500)
                    expect(tp.locator("#dlg-lists")).not_to_be_visible()
                    touch_drag(tp, cdp, 200, 500, -160)
                    expect(tp.locator("#dlg-lists")).to_be_visible()
                    tp.keyboard.press("Escape")
                    expect(tp.locator("#dlg-lists")).not_to_be_visible()
                    tp.wait_for_timeout(500)

                    # with the menu open, a pull closes it and does not sync
                    tp.wait_for_timeout(1000)
                    tp.tap("#settings-btn")
                    expect(tp.locator("#dlg-lists")).to_be_visible()
                    box = tp.locator("#dlg-lists").bounding_box()
                    syncs.clear()
                    touch_drag(tp, cdp, 200, box["y"] + 40, 30, steps=15)
                    tp.wait_for_timeout(500)
                    expect(tp.locator("#dlg-lists")).to_be_visible()
                    assert tp.evaluate("document.querySelector('#dlg-lists').style.transform") == "", "menu no snap back"
                    touch_drag(tp, cdp, 200, box["y"] + 40, 150, steps=15)
                    expect(tp.locator("#dlg-lists")).not_to_be_visible()
                    tp.wait_for_timeout(800)
                    assert not syncs, "pull with dialog open synced"

                    # the edit sheet follows a pull: a short pull leaves it open, a long one closes it
                    sheet_text = "pull sheet " + uuid.uuid4().hex[:5]
                    add(tp, sheet_text)
                    row(tp, sheet_text).locator("[data-act=edit]").tap()
                    expect(tp.locator("#dlg-edit")).to_be_visible()
                    tp.wait_for_timeout(500)
                    box = tp.locator("#dlg-edit").bounding_box()
                    assert abs(box["y"] + box["height"] - 844) < 2, "phone: edit sheet not at the bottom"
                    touch_drag(tp, cdp, 200, box["y"] + 14, 30)
                    tp.wait_for_timeout(500)
                    expect(tp.locator("#dlg-edit")).to_be_visible()
                    assert tp.evaluate("document.querySelector('#dlg-edit').style.transform") == "", "no snap back"
                    touch_drag(tp, cdp, 200, box["y"] + 14, 150)
                    expect(tp.locator("#dlg-edit")).not_to_be_visible()
                    assert tp.evaluate("document.querySelector('#dlg-edit').style.transform") == "", "transform left"

                    tp.tap("#settings-btn")
                    tp.tap("#dlg-lists [data-act=settings]")
                    tp.tap("#dlg-sub [data-page=app]")
                    expect(tp.locator("#dlg-sub [data-act=reload-app]")).to_be_visible()
                finally:
                    tctx.close()

            check("touch: pull to sync, pull closes dialog", touch_checks)

            def dock_menu():
                page.set_viewport_size({"width": 360, "height": 740})
                try:
                    expect(page.locator("#dock-menu")).to_be_hidden()  # the Lists tab in the bottom bar replaces it
                    b = page.locator("#tabs [data-tab=lists]").bounding_box()
                    assert b["width"] >= 44 and b["height"] >= 44, b
                    open_add(page)
                    f = page.locator(".add-field").bounding_box()
                    assert f["width"] >= 280, f"input too narrow: {f['width']}"
                    blur_all(page)
                    page.click("#tabs [data-tab=lists]")
                    expect(page.locator("#list-name")).to_have_text("Lists")
                    expect(page.locator("#dlg-lists")).not_to_be_visible()
                    # pin a list into the bar: a sixth slot that still fits at 360 px
                    pin = page.locator("#items .menu-li", has=page.locator(".name", has_text=shop)).first.locator(".pinbtn")
                    pin.click()
                    expect(pin).to_have_attribute("aria-pressed", "true")
                    expect(page.locator("#tabs .tab")).to_have_count(6)
                    expect(page.locator("#tabs .tab-t")).to_have_text(["Inbox", "Today", "Next", "Projects", shop, "Lists"])
                    for t in page.locator("#tabs .tab").all():
                        bb = t.bounding_box()
                        assert bb["width"] >= 44 and bb["x"] >= 0 and bb["x"] + bb["width"] <= 360, bb
                    for scheme in ("light", "dark"):
                        page.emulate_media(color_scheme=scheme)
                        page.wait_for_timeout(300)
                        page.locator(".dock").screenshot(path=f"web/tests/screenshots/dock-menu-{scheme}.png")
                    page.locator("#tabs [data-tab=pinned]").click()
                    expect(page.locator("#list-name")).to_have_text(shop)
                    expect(page.locator("#tabs [data-tab=pinned]")).to_have_attribute("aria-current", "page")
                    expect(page.locator("#tabs [data-tab=lists]")).not_to_have_class(re.compile(r"\bon\b"))
                    assert page.evaluate("JSON.parse(localStorage.getItem('todo-prefs')).tabList") != ""
                    # unpin from the Lists screen again
                    page.click("#tabs [data-tab=lists]")
                    page.locator("#items .menu-li", has=page.locator(".name", has_text=shop)).first.locator(".pinbtn").click()
                    expect(page.locator("#tabs .tab")).to_have_count(5)
                finally:
                    page.emulate_media(color_scheme=None)
                    page.set_viewport_size({"width": 390, "height": 844})
                open_list(page, shop)

            check("dock: the Lists tab opens the Lists screen; one list can be pinned as a sixth slot at 360 px", dock_menu)


            def tag_checks():
                blur_all(page)
                page.keyboard.press("Escape")
                expect(page.locator("#list-name")).to_have_text(shop)
                carrots = f"Korenje {tag}"
                fill_add(page, f"{carrots} #mealprep @lidl")
                expect(page.locator("#add-hint")).to_contain_text("#mealprep")
                expect(page.locator("#chips [data-tagchip=mealprep]")).to_be_visible()
                submit_add(page)
                blur_all(page)
                grp = page.locator("section.tag-group[data-tag=mealprep]")
                expect(grp.locator(".ghead")).to_contain_text("#mealprep")
                expect(grp.locator(".t", has_text=carrots)).to_be_visible()
                expect(grp.locator(".tagpill")).to_have_text("#mealprep")
                it = wait_for(lambda: api.item(carrots), what="tagged item on server")
                assert it["tags"] == ["mealprep"] and it["store"] == "Lidl", it
                # the tag header comes before the store groups
                first = page.locator("#items section.group").first
                assert first.get_attribute("data-tag") == "mealprep", first.get_attribute("data-tag")
                # tap the header: collapse, survives a reload, tap again: expand
                grp.locator(".ghead-btn").click()
                expect(grp.locator(".t")).to_have_count(0)
                safe_reload(page)
                expect(page.locator("#list-name")).to_have_text(shop)
                expect(page.locator("section.tag-group[data-tag=mealprep] .t")).to_have_count(0)
                page.locator("section.tag-group[data-tag=mealprep] .ghead-btn").click()
                expect(page.locator("section.tag-group[data-tag=mealprep] .t", has_text=carrots)).to_be_visible()

            check("tags: '#mealprep @lidl' groups under #mealprep, collapse persists", tag_checks)

            def tag_chip_row():
                t = f"tagrow {tag}"
                open_list(page, "Inbox")
                add(page, t)
                synced(page, t)
                row(page, t).locator("[data-act=edit]").click()
                sheet = page.locator("#dlg-edit")
                expect(sheet).to_be_visible()
                top = lambda sel: sheet.locator(sel).first.bounding_box()["y"]
                # Compact chips (32 px, 6 px gaps) may wrap Add tag onto a second short row; it must flow with the chips, not sit apart.
                assert abs(top("[data-chip=tag]") - top("[data-chip=list]")) < 40, "Add tag chip is not in the chip row"
                sheet.locator("[data-chip=tag]").click()
                inp = sheet.locator(".sc-picks input")
                expect(inp).to_be_visible()
                inp.fill("rowtag")
                inp.press("Enter")
                expect(sheet.locator("[data-tag=rowtag]")).to_be_visible()
                assert abs(top("[data-tag=rowtag]") - top("[data-chip=list]")) < 40, "tag chip is not in the chip row"
                sheet.locator("[data-clear-tag=rowtag]").click()
                expect(sheet.locator("[data-tag=rowtag]")).to_have_count(0)
                sheet.locator("[data-chip=repeat]").click()
                expect(sheet.locator(".sc-picks")).to_be_visible()
                page.keyboard.press("Escape")
                esc_all(page)
                open_list(page, shop)

            check("edit sheet: Add tag chip shares the chip row", tag_chip_row)

            def back_layers():
                blur_all(page)
                esc_all(page)
                url0 = page.url
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                page.go_back()
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                expect(page.locator("#dlg-lists")).to_be_visible()
                page.go_back()
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                assert page.url == url0, (page.url, url0)
                assert page.evaluate("history.state") is None
                # closing by Esc leaves no entries behind
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                expect(page.locator("#dlg-lists")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                page.wait_for_timeout(300)
                assert page.url == url0
                # a leftover layer entry would show as history.state {layer: 1}
                assert page.evaluate("history.state") is None, page.evaluate("history.state")

            check("menu: back gesture closes one layer, Esc leaves no history", back_layers)

            def settings_checks():
                blur_all(page)
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                page.click("#dlg-sub [data-page=lists]")
                expect(page.locator("#dlg-sub h2")).to_have_text("Lists")
                for k in ("next", "projects", "reference"):
                    expect(page.locator(f"#dlg-sub [data-pref={k}]")).to_have_count(1)
                for k in ("today_on", "focus_on"):  # a setting of the account, not of the device
                    expect(page.locator(f"#dlg-sub [data-screen-set={k}]")).to_have_count(1)
                # Next off: the tab and the screen go; back on again
                page.locator("#dlg-sub [data-pref=next] [data-v=false]").click()
                esc_all(page)
                expect(page.locator("#tabs [data-tab=next]")).to_have_count(0)
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                page.click("#dlg-sub [data-page=lists]")
                page.locator("#dlg-sub [data-pref=next] [data-v=true]").click()
                esc_all(page)
                expect(page.locator("#tabs [data-tab=next]")).to_have_count(1)
                safe_reload(page)  # persisted per device
                expect(page.locator("#tabs [data-tab=next]")).to_have_count(1)
                # row swipe (default mode): right ticks; left on a shopping row deletes
                def swipe_row(text, dx):
                    expect(row(page, text)).to_be_visible()
                    for _ in range(10):  # a sync can re-draw the rows while one is scrolled to; look it up again
                        try:
                            row(page, text).scroll_into_view_if_needed(timeout=1000)
                            break
                        except PWError:
                            page.wait_for_timeout(200)
                    bb = row(page, text).bounding_box()
                    x, y = bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2
                    page.mouse.move(x, y)
                    page.mouse.down()
                    page.mouse.move(x + dx / 2, y, steps=4)
                    page.mouse.move(x + dx, y, steps=4)
                    page.mouse.up()

                t = f"swipe {tag}"
                add(page, t)
                synced(page, t)
                swipe_row(t, 150)
                expect(page.locator("#list-name")).to_have_text(shop)
                expect(page.locator(".row .t", has_text=t)).to_have_count(0)
                t2 = f"swipe2 {tag}"
                add(page, t2)
                synced(page, t2)
                swipe_row(t2, -150)
                expect(page.locator(".row .t", has_text=t2)).to_have_count(0)
                expect(page.locator("#toast")).to_contain_text("Deleted")
                # restore defaults
                page.evaluate(f"localStorage.setItem('todo-prefs', JSON.stringify({OLD_PREFS}))")
                safe_reload(page)
                expect(page.locator("#list-name")).to_have_text(shop)

            if a.user2:

                def synced_colour():
                    name = f"Colour {tag}"
                    page.keyboard.press("Escape")
                    c1 = Api(a.base, a.user, a.password).c
                    lid = c1.post("/api/lists", json={"name": name, "kind": "tasks"}).json()["id"]
                    r = c1.post(f"/api/lists/{lid}/members", json={"username": a.user2})
                    r.raise_for_status()
                    open_menu(page)
                    page.click("#sync-now")
                    page.keyboard.press("Escape")
                    open_menu(page)
                    row_ = page.locator("#dlg-lists .menu-li", has=page.locator(".name", has_text=name)).first
                    expect(row_).to_be_visible(timeout=10000)
                    row_.locator(".more-btn").click()
                    page.locator("#dlg-sub .swatch[data-c='5']").click()
                    expect(page.locator("#dlg-sub .swatch[data-c='5']")).to_have_attribute("aria-pressed", "true")
                    wait_for(lambda: next(x for x in c1.get("/api/lists").json() if x["id"] == lid)["color"] == 5,
                             what="colour on server")
                    esc_all(page)
                    ctx2 = fast(p.chromium.launch(headless=not a.headed).new_context(viewport={"width": 390, "height": 844}))
                    pb = ctx2.new_page()
                    login(pb, base, a.user2, a.password2)
                    open_menu(pb)
                    pb.click("#sync-now")
                    pb.keyboard.press("Escape")
                    open_menu(pb)
                    li = pb.locator("#dlg-lists .menu-li", has=pb.locator(".name", has_text=name)).first
                    expect(li).to_have_attribute("data-c", "5", timeout=10000)
                    ctx2.close()

                check("list colour syncs to another user", synced_colour)

            check("settings: screens on and off, swipe on a row", settings_checks)

            def settings_subpages():
                blur_all(page)
                url0 = page.url
                n0 = page.evaluate("history.length")
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                page.click("#dlg-sub [data-page=onehand]")
                expect(page.locator("#dlg-sub h2")).to_have_text("One hand")
                page.go_back()  # phone back gesture: subpage -> Settings list
                expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                expect(page.locator("#dlg-lists")).to_be_visible()
                page.click("#dlg-sub [data-page=app]")
                page.click("#dlg-sub .back")  # back button: same
                expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                page.click("#dlg-sub [data-page=app]")
                page.keyboard.press("Escape")  # Esc: also to the list
                expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                page.click("#dlg-sub [data-page=app]")
                page.mouse.click(5, 5)  # backdrop from a subpage closes the sheet and leaves no entry
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                esc_all(page)
                page.wait_for_timeout(200)
                assert page.url == url0 and page.evaluate("history.state") is None, "history not clean"

            check("settings: subpages, back, Esc, history", settings_subpages)

            def title_menu():
                blur_all(page)
                page.click("#title-btn")
                expect(page.locator("#dlg-lists")).to_be_visible()
                expect(page.locator("#lpop")).to_have_count(0)
                expect(page.locator("#dlg-lists .menu-li[aria-current=true]")).to_contain_text(shop)
                page.locator("#dlg-lists .menu-li", has_text="Inbox").locator(".menu-btn").click()
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                expect(page.locator("#list-name")).to_have_text("Inbox")
                page.click("#title-btn")
                page.locator("#dlg-lists .menu-li", has_text=shop).locator(".menu-btn").click()
                expect(page.locator("#list-name")).to_have_text(shop)

            check("title opens the menu, which switches list", title_menu)

            def sidebar():
                blur_all(page)
                expect(page.locator("#side")).not_to_be_visible()  # phone width
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    expect(page.locator("#side")).to_be_visible()
                    rows = page.locator("#side-lists .menu-li")
                    expect(rows.filter(has_text=shop)).to_have_attribute("aria-current", "true")
                    rows.filter(has_text="Inbox").locator(".menu-btn").click()
                    expect(page.locator("#list-name")).to_have_text("Inbox")
                    expect(rows.filter(has_text="Inbox")).to_have_attribute("aria-current", "true")
                    rows.filter(has_text=shop).locator(".menu-btn").click()
                    expect(page.locator("#list-name")).to_have_text(shop)
                    expect(rows.filter(has_text=shop)).to_have_attribute("aria-current", "true")
                    expect(page.locator("#pills")).to_have_count(0)
                    expect(page.locator("#strip")).to_have_count(0)
                    for gone in ("Waiting", "Someday", "Tasks"):
                        expect(rows.filter(has_text=re.compile(f"^\\s*{gone}\\s*$"))).to_have_count(0)
                    expect(page.locator("#side-lists .plabel")).to_have_text("Lists")
                    expect(page.locator("#dock-menu")).not_to_be_visible()
                    page.mouse.move(700, 400)
                    page.wait_for_timeout(500)  # list-switch fade is 220 ms
                    page.screenshot(path=str(Path(__file__).parent / "screenshots" / "sidebar-desktop.png"))
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})
                expect(page.locator("#side")).not_to_be_visible()

            check("wide screen: sidebar lists, switches list; hidden on phone", sidebar)

            def desktop_modals():
                page.evaluate("document.activeElement?.blur()")
                page.set_viewport_size({"width": 1280, "height": 800})
                shots = os.environ.get("E2E_SHOTS")
                try:
                    text = "modal " + uuid.uuid4().hex[:5]
                    add(page, text)
                    row(page, text).locator("[data-act=edit]").click()
                    expect(page.locator("#dlg-edit")).to_be_visible()
                    page.wait_for_timeout(500)
                    b = page.locator("#dlg-edit").bounding_box()
                    assert abs(b["x"] + b["width"] / 2 - 640) < 2, f"not centered: {b}"
                    assert b["y"] > 10 and b["y"] + b["height"] < 790, f"touches an edge: {b}"
                    assert 700 <= b["width"] <= 705, b  # 55vw of a 1280px window
                    if shots:
                        page.screenshot(path=f"{shots}/desktop-edit-sheet.png")
                    page.keyboard.press("Escape")
                    expect(page.locator("#dlg-edit")).not_to_be_visible()
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                    page.wait_for_timeout(500)
                    b = page.locator("#dlg-lists").bounding_box()
                    assert abs(b["x"] + b["width"] / 2 - 640) < 2 and b["y"] > 10, f"settings: {b}"
                    if shots:
                        page.screenshot(path=f"{shots}/desktop-settings.png")
                    page.mouse.click(5, 5)  # backdrop: closes the top layer only
                    expect(page.locator("#dlg-sub")).not_to_be_visible()
                    esc_all(page)
                    expect(page.locator("#dlg-lists")).not_to_be_visible()
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("wide screen: sheets are centered modals", desktop_modals)

            def keyboard_keys():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    expect(page.locator("#list-name")).to_have_text(shop)
                    ka, kb = f"kbd a {tag}", f"kbd b {tag}"
                    add(page, ka)
                    add(page, kb)
                    # typing in the add box must not trigger shortcuts
                    fill_add(page, "")
                    page.keyboard.type("jxdd?")
                    expect(page.locator("#add-input")).to_have_value("jxdd?")
                    expect(page.locator("#dlg-keys")).to_have_count(0)
                    expect(page.locator(".row.kcur")).to_have_count(0)
                    fill_add(page, "")
                    page.keyboard.press("Escape")
                    assert page.evaluate("document.activeElement.id") != "add-input", "Esc should blur the add box"
                    page.keyboard.press("j")
                    expect(page.locator(".row.kcur")).to_have_count(1)
                    first = page.locator(".row.kcur .t").inner_text()
                    page.keyboard.press("j")
                    second = page.locator(".row.kcur .t").inner_text()
                    assert second != first, "j should move the cursor"
                    page.keyboard.press("k")
                    expect(page.locator(".row.kcur .t")).to_have_text(first)
                    page.keyboard.press("G")
                    last = page.locator(".row.kcur .t").inner_text()
                    page.keyboard.press("g")
                    page.keyboard.press("g")
                    expect(page.locator(".row.kcur .t")).to_have_text(first)
                    # x ticks the cursor item
                    target = page.locator(".row.kcur .t").inner_text()
                    page.keyboard.press("x")
                    wait_for(lambda: page.locator(".row", has=page.locator(".t", has_text=target)).first.evaluate(
                        "e => e.classList.contains('checked') || !!e.closest('.done-card')"), what="item ticked")
                    # dd deletes, Undo restores
                    blur_all(page)
                    page.keyboard.press("j")
                    victim = page.locator(".row.kcur .t").inner_text()
                    page.keyboard.press("Delete")
                    expect(page.locator(".row .t", has_text=victim)).to_have_count(0)
                    page.locator("#toast button, .toast button").first.click()
                    expect(page.locator(".row .t", has_text=victim)).to_have_count(1)
                    # with a row focused, l moves that task (sheet), Esc closes it; without one it steps to the next list
                    page.keyboard.press("l")
                    expect(page.locator("#dlg-lists")).to_be_visible()
                    expect(page.locator("#dlg-lists h2")).to_contain_text("Move 1 item")
                    page.keyboard.press("Escape")
                    expect(page.locator("#dlg-lists")).not_to_be_visible()
                    # J switches list, K switches back
                    page.keyboard.press("J")
                    expect(page.locator("#list-name")).not_to_have_text(shop)
                    page.keyboard.press("K")
                    expect(page.locator("#list-name")).to_have_text(shop)
                    page.keyboard.press("1")
                    expect(page.locator("#list-name")).to_have_text("Today")
                    page.keyboard.press("2")
                    expect(page.locator("#list-name")).to_have_text("Inbox")
                    page.keyboard.press("3")
                    expect(page.locator("#list-name")).to_have_text("Focus")
                    page.keyboard.press("4")
                    expect(page.locator("#list-name")).to_have_text("Next")
                    page.keyboard.press("5")
                    expect(page.locator("#list-name")).to_have_text("Projects")
                    page.keyboard.press("6")  # after the five screens come Reference (if there are notes), then the kept lists
                    expect(page.locator("#list-name")).to_have_text(re.compile(f"^(Reference|{re.escape(shop)})$"))
                    page.keyboard.press("?")
                    expect(page.locator("#dlg-keys")).to_be_visible()
                    page.keyboard.press("j")  # ignored while a sheet is open
                    page.keyboard.press("Escape")
                    expect(page.locator("#dlg-keys")).not_to_be_visible()
                finally:
                    page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                    page.set_viewport_size({"width": 390, "height": 844})
                    blur_all(page)
                    open_list(page, shop)

            check("keyboard: j/k, x, Delete + undo, l moves, J/K, ?, ignored while typing", keyboard_keys)

            def context_menus():
                page.set_viewport_size({"width": 1280, "height": 800})
                shots = os.environ.get("E2E_SHOTS")
                undo = lambda: page.locator("#toast button").click()
                try:
                    side = page.locator("#side-lists .menu-li")
                    side.filter(has_text="Inbox").locator(".menu-btn").click()
                    expect(page.locator("#list-name")).to_have_text("Inbox")
                    t1, t2, t3 = f"ctx a {tag}", f"ctx b {tag}", f"ctx c {tag}"
                    for t in (t1, t2, t3):
                        add(page, t)
                        synced(page, t)
                    blur_all(page)
                    panel = page.locator(".ctxm-panel")

                    # right-click -> Move to -> list, then Undo
                    row(page, t1).locator(".t").click(button="right")
                    expect(panel.first).to_be_visible()
                    names = [x.strip() for x in panel.first.locator(".ctxm-item").all_inner_texts()]
                    for want in ("Edit", "Complete", "Postpone", "Move to", "Delete"):
                        assert any(n.startswith(want) for n in names), (want, names)
                    if shots:
                        os.makedirs(shots, exist_ok=True)
                        page.mouse.move(2, 2)  # hover must not hide the shot of the menu items
                        page.screenshot(path=str(Path(shots) / "task-menu.png"))
                    panel.first.locator(".ctxm-item", has_text="Move to…").click()
                    expect(page.locator("#dlg-lists h2")).to_contain_text("Move 1 item")
                    page.locator("#sel-move-lists .menu-btn", has_text=shop).click()
                    expect(row(page, t1)).to_have_count(0)
                    wait_for(lambda: (api.item(t1) or {}).get("list_id") == side.filter(has_text=shop).get_attribute("data-list"), what="moved on server")
                    undo()
                    expect(row(page, t1)).to_be_visible()

                    # right-click -> Postpone -> Tomorrow sets the due date only
                    row(page, t2).locator(".t").click(button="right")
                    panel.first.locator(".ctxm-item", has_text="Postpone").hover()
                    expect(panel).to_have_count(2)
                    if shots:
                        page.screenshot(path=str(Path(shots) / "task-menu-postpone.png"))
                    panel.nth(1).locator(".ctxm-item", has_text="Tomorrow").click()
                    expect(panel).to_have_count(0)
                    tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
                    wait_for(lambda: (api.item(t2) or {}).get("due") == tomorrow, what="due tomorrow")
                    expect(row(page, t2).locator(".meta")).to_contain_text("Tomorrow")
                    undo()
                    wait_for(lambda: not (api.item(t2) or {}).get("due"), what="due undone")

                    # Pick date... opens the editor with the date choices showing
                    row(page, t2).locator(".t").click(button="right")
                    panel.first.locator(".ctxm-item", has_text="Postpone").click()
                    panel.nth(1).locator(".ctxm-item", has_text="Pick date").click()
                    expect(page.locator("#dlg-edit input[name=due-pick]")).to_be_visible()
                    page.keyboard.press("Escape")
                    esc_all(page)

                    # right-click -> Delete, Undo
                    row(page, t3).locator(".t").click(button="right")
                    panel.first.locator(".ctxm-item", has_text="Delete").click()
                    expect(row(page, t3)).to_have_count(0)
                    undo()
                    expect(row(page, t3)).to_be_visible()

                    # menu closes on Escape and on an outside click; arrows + Enter work
                    row(page, t3).locator(".t").click(button="right")
                    page.keyboard.press("Escape")
                    expect(panel).to_have_count(0)
                    row(page, t3).locator(".t").click(button="right")
                    page.mouse.click(1200, 700)
                    expect(panel).to_have_count(0)
                    row(page, t3).locator(".t").click(button="right")
                    page.keyboard.press("Home")
                    page.keyboard.press("ArrowDown")
                    page.keyboard.press("Enter")  # second item: Complete
                    expect(panel).to_have_count(0)
                    wait_for(lambda: (api.item(t3) or {}).get("done"), what="completed from the menu")
                    undo()
                    wait_for(lambda: not (api.item(t3) or {}).get("done"), what="completion undone")

                    # keyboard: ArrowDown focuses a row, l moves it, x completes, Shift+F10 opens the menu
                    blur_all(page)
                    page.keyboard.press("ArrowDown")
                    focused = page.locator("#items .row:focus")
                    expect(focused).to_have_count(1)
                    moved = focused.locator(".t").inner_text()
                    page.keyboard.press("l")
                    expect(page.locator("#dlg-lists h2")).to_contain_text("Move 1 item")
                    page.keyboard.press("ArrowDown")
                    page.keyboard.press("Enter")
                    expect(row(page, moved)).to_have_count(0)
                    undo()
                    expect(row(page, moved)).to_be_visible()
                    expect(page.locator("#items .row:focus")).to_have_count(1)  # focus came back to a row
                    blur_all(page)
                    page.keyboard.press("ArrowDown")
                    target = page.locator("#items .row:focus .t").inner_text()
                    page.keyboard.press("x")
                    wait_for(lambda: (api.item(target) or {}).get("done"), what="x completes the focused row")
                    page.keyboard.press("u")  # undo from the toast
                    wait_for(lambda: not (api.item(target) or {}).get("done"), what="x undone")
                    page.keyboard.press("Shift+F10")
                    expect(panel.first).to_be_visible()
                    expect(panel.first.locator(".ctxm-item:focus")).to_have_count(1)
                    page.keyboard.press("Escape")
                    expect(panel).to_have_count(0)
                    expect(page.locator("#items .row:focus")).to_have_count(1)
                    # d opens the editor with the date choices; closing it returns focus to the row
                    page.keyboard.press("d")
                    expect(page.locator("#dlg-edit .sc-picks [data-pick=tomorrow]")).to_be_visible()
                    page.keyboard.press("Escape")
                    esc_all(page)
                    expect(page.locator("#items .row:focus")).to_have_count(1)

                    # right-click a list in the sidebar
                    side.filter(has_text=shop).click(button="right")
                    expect(panel.first).to_be_visible()
                    names = [x.strip() for x in panel.first.locator(".ctxm-item").all_inner_texts()]
                    for want in ("Open", "Rename", "Colour", "Share", "Delete"):
                        assert any(n.startswith(want) for n in names), (want, names)
                    if shots:
                        page.screenshot(path=str(Path(shots) / "list-menu.png"))
                    panel.first.locator(".ctxm-item", has_text="Colour").hover()
                    expect(panel.nth(1).locator(".ctxm-item")).to_have_count(8)
                    page.keyboard.press("Escape")
                    page.keyboard.press("Escape")
                    expect(panel).to_have_count(0)
                    side.filter(has_text="Inbox").click(button="right")
                    names = [x.strip() for x in panel.first.locator(".ctxm-item").all_inner_texts()]
                    assert not any(n.startswith("Delete") for n in names), names
                    page.keyboard.press("Escape")
                finally:
                    page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                    page.set_viewport_size({"width": 390, "height": 844})
                    blur_all(page)
                    open_list(page, shop)

            check("context menus: right-click task and list, l / x / Shift+F10 on a focused row", context_menus)

            def sheet_keys():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    long = f"wrap {tag} " + "very long task text " * 8
                    open_list(page, "Inbox")
                    add(page, f"keys {tag}")
                    page.keyboard.press("Escape")
                    row(page, f"keys {tag}").locator("[data-act=edit]").click()
                    sheet = page.locator("#dlg-edit")
                    expect(sheet).to_be_visible()
                    expect(sheet).to_be_focused()
                    expect(page.locator("#dlg-edit .sh-title")).to_have_css("min-height", "36px")
                    h0 = page.locator("#dlg-edit .sh-text").bounding_box()["height"]
                    page.keyboard.press("e")
                    expect(page.locator("#dlg-edit .sh-text")).to_be_focused()
                    page.fill("#dlg-edit .sh-text", long)
                    h1 = page.locator("#dlg-edit .sh-text").bounding_box()["height"]
                    assert h1 > h0 + 20, f"text field did not grow: {h0} -> {h1}"
                    assert page.evaluate("(() => { const e = document.querySelector('#dlg-edit .sh-text'); return e.scrollWidth <= e.clientWidth + 1; })()"), "text overflows horizontally"
                    assert page.evaluate("(() => { const e = document.querySelector('#dlg-edit'); return e.scrollWidth <= e.clientWidth + 1; })()"), "sheet overflows horizontally"
                    # pasted line breaks become spaces
                    page.fill("#dlg-edit .sh-text", f"keys {tag}")
                    page.evaluate("(() => { const e = document.querySelector('#dlg-edit .sh-text'); e.value = 'a\\nb'; e.dispatchEvent(new Event('input', {bubbles: true})); })()")
                    expect(page.locator("#dlg-edit .sh-text")).to_have_value("a b")
                    page.fill("#dlg-edit .sh-text", f"keys {tag}")
                    # Esc leaves the field, then closes the sheet
                    if page.locator("#dlg-edit .sug-b").count():  # the run tag in the text matches a list name: Esc hides that row first
                        page.keyboard.press("Escape")
                    page.keyboard.press("Escape")
                    expect(sheet).to_be_visible()
                    assert page.evaluate("document.activeElement.id") == "dlg-edit"
                    page.keyboard.press("n")
                    expect(page.locator("#dlg-edit .sh-notes")).to_be_focused()
                    page.keyboard.press("Escape")
                    page.keyboard.press("d")
                    expect(page.locator("#dlg-edit [data-chip=date]")).to_have_attribute("aria-expanded", "true")
                    page.keyboard.press("Escape")
                    expect(sheet).not_to_be_visible()
                    row(page, f"keys {tag}").locator("[data-act=edit]").click()
                    expect(sheet).to_be_focused()
                    page.keyboard.press("r")
                    expect(page.locator("#dlg-edit [data-chip=remind]")).to_have_attribute("aria-expanded", "true")
                    page.keyboard.press("t")
                    expect(page.locator("#dlg-edit input[name=tag]")).to_be_focused()
                    page.keyboard.press("Escape")
                    page.keyboard.press("l")
                    expect(page.locator("#dlg-edit [data-chip=list]")).to_have_attribute("aria-expanded", "true")
                    # Enter in the text saves, no line break; Ctrl+Enter saves from the sheet
                    page.keyboard.press("e")
                    page.keyboard.type(" more")
                    page.keyboard.press("Enter")
                    expect(sheet).not_to_be_visible()
                    expect(page.locator(".row .t", has_text=f"keys {tag} more")).to_be_visible()
                    row(page, f"keys {tag} more").locator("[data-act=edit]").click()
                    page.keyboard.press("n")
                    page.keyboard.type("hello")
                    page.keyboard.press("Control+Enter")
                    expect(sheet).not_to_be_visible()
                    # the avatar menu opens with a comma
                    blur_all(page)
                    page.keyboard.press(",")
                    expect(page.locator("#dlg-lists")).to_be_visible()
                    page.keyboard.press("Escape")
                    expect(page.locator("#dlg-lists")).not_to_be_visible()
                finally:
                    page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                    page.set_viewport_size({"width": 390, "height": 844})
                    blur_all(page)
                    open_list(page, shop)

            check("sheet keys: wrap, e/n/d/r/t/l, Esc, Ctrl+Enter, comma opens menu", sheet_keys)

            def sheet_links():
                url = "https://example.org/e2e-link"
                t = f"links {tag}"
                open_list(page, "Inbox")
                add(page, t)
                synced(page, t)
                row(page, t).locator("[data-act=edit]").click()
                page.fill("#dlg-edit .sh-text", f"{t} see {url} now")
                page.fill("#dlg-edit .sh-notes", f"note {url}")
                page.click("#dlg-edit [data-act=save]")
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                assert wait_for(lambda: (api.item(f"{t} see {url} now") or {}).get("notes") == f"note {url}", what="saved with links")
                blur_all(page)
                row(page, f"{t} see").locator("[data-act=edit]").click(position={"x": 3, "y": 3})  # the middle can be a link
                sheet = page.locator("#dlg-edit")
                expect(sheet).to_be_visible()
                sheet_armed(page)
                # read-only view first: links are anchors, the fields are not being edited
                expect(sheet.locator(".sh-view[data-view=text] a.lnk")).to_have_attribute("href", url)
                expect(sheet.locator(".sh-view[data-view=notes] a.lnk")).to_have_attribute("href", url)
                expect(sheet.locator(".sh-vt")).to_be_visible()
                assert not page.evaluate("document.activeElement.matches('textarea')"), "a field has focus before any tap"
                # clicking a link opens a new tab and does not start editing
                with page.context.expect_page() as np:
                    sheet.locator(".sh-view[data-view=text] a.lnk").click()
                np.value.close()
                expect(sheet.locator(".sh-vt")).to_be_visible()
                # clicking elsewhere in the text switches to editing, caret in the field
                sheet.locator(".sh-vt").click(position={"x": 5, "y": 12})
                expect(page.locator("#dlg-edit textarea.sh-text")).to_be_focused()
                expect(sheet.locator(".sh-vt")).to_be_hidden()
                assert page.evaluate("document.querySelector('#dlg-edit .sh-text').selectionStart") <= 3, "caret not at the click point"
                # notes: still a view; a click on empty space edits
                expect(sheet.locator(".sh-vn")).to_be_visible()
                sheet.locator(".sh-vn").click(position={"x": 200, "y": 8})
                expect(page.locator("#dlg-edit textarea.sh-notes")).to_be_focused()
                # empty notes: a visible placeholder that starts editing
                page.fill("#dlg-edit .sh-notes", "")
                page.click("#dlg-edit [data-act=save]")
                expect(sheet).not_to_be_visible()
                assert wait_for(lambda: (api.item(f"{t} see {url} now") or {}).get("notes") == "", what="notes cleared")
                row(page, f"{t} see").locator("[data-act=edit]").click(position={"x": 3, "y": 3})  # the middle can be a link
                sheet_armed(page)
                ph = sheet.locator(".sh-vn.ph")
                expect(ph).to_have_text("Notes")
                ph.click()
                expect(page.locator("#dlg-edit textarea.sh-notes")).to_be_focused()
                page.click("#dlg-edit [data-act=save]")
                expect(sheet).not_to_be_visible()
                # laptop keys: e edits the text, n the notes
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    row(page, f"{t} see").locator("[data-act=edit]").click(position={"x": 3, "y": 3})
                    expect(sheet.locator(".sh-vt")).to_be_visible()
                    sheet_armed(page)
                    page.keyboard.press("e")
                    expect(page.locator("#dlg-edit textarea.sh-text")).to_be_focused()
                    page.keyboard.press("Escape")
                    page.keyboard.press("n")
                    expect(page.locator("#dlg-edit textarea.sh-notes")).to_be_focused()
                finally:
                    page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                    page.set_viewport_size({"width": 390, "height": 844})
                    blur_all(page)

            check("edit sheet: links clickable until a tap on the field starts editing", sheet_links)

            def tick_toast():
                t = f"tickundo {tag}"
                open_list(page, "Inbox")
                add(page, t)
                synced(page, t)
                blur_all(page)
                row(page, t).locator("[data-act=tick]").click()
                expect(page.locator("#toast")).to_contain_text(f"Done: {t}")
                assert wait_for(lambda: (api.item(t) or {}).get("done"), what="done on server")
                page.click("#toast button")
                assert wait_for(lambda: not (api.item(t) or {}).get("done", True), what="Undo reopens")
                # unticking shows no toast
                page.evaluate("document.getElementById('toast').hidden = true")
                expect(row(page, t)).to_have_count(1)
                # laptop: u presses Undo
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    blur_all(page)
                    row(page, t).locator("[data-act=tick]").click()
                    expect(page.locator("#toast")).to_contain_text(f"Done: {t}")
                    assert wait_for(lambda: (api.item(t) or {}).get("done"), what="done again")
                    blur_all(page)
                    page.keyboard.press("u")
                    assert wait_for(lambda: not (api.item(t) or {}).get("done", True), what="u undoes")
                    expect(page.locator("#toast")).to_be_hidden()
                    # the setting turns the toast off
                    page.evaluate("localStorage.setItem('todo-prefs', JSON.stringify({undoTick: false}))")
                    safe_reload(page)
                    open_list(page, "Inbox")
                    page.evaluate("document.getElementById('toast').hidden = true")
                    row(page, t).locator("[data-act=tick]").click()
                    assert wait_for(lambda: (api.item(t) or {}).get("done"), what="done without toast")
                    page.wait_for_timeout(400)
                    expect(page.locator("#toast")).to_be_hidden()
                finally:
                    page.evaluate("localStorage.removeItem('todo-prefs')")
                    safe_reload(page)
                    page.set_viewport_size({"width": 390, "height": 844})
                    blur_all(page)
                    open_list(page, shop)

            check("tick: Done toast with Undo, u undoes, setting turns it off", tick_toast)

            def tick_setting():
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                page.click("#dlg-sub [data-page=items]")
                seg = page.locator("#dlg-sub [data-pref=undoTick]")
                expect(seg.locator("[data-v=true]")).to_have_attribute("aria-pressed", "true")
                seg.locator("[data-v=false]").click()
                assert page.evaluate("JSON.parse(localStorage.getItem('todo-prefs')).undoTick") is False
                seg.locator("[data-v=true]").click()
                esc_all(page)
                page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)
                open_list(page, shop)

            check("settings: Undo after ticking, on by default", tick_setting)

            def one_hand_prefs():
                t = f"onehand-{int(time.time())}"
                open_list(page, "Inbox")
                add(page, t)
                synced(page, t)
                blur_all(page)
                prefs = lambda k: page.evaluate(f"JSON.parse(localStorage.getItem('todo-prefs') || '{{}}').{k}")
                try:
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=onehand]")
                    for k in ("tickRight", "bottomList"):
                        seg = page.locator(f"#dlg-sub [data-pref={k}]")
                        expect(seg.locator("[data-v=false]")).to_have_attribute("aria-pressed", "true")
                        seg.locator("[data-v=true]").click()
                        assert prefs(k) is True, k
                    # takes effect at once, no reload
                    assert page.evaluate("document.documentElement.classList.contains('tick-right') && document.documentElement.classList.contains('bottom-list')")
                    page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                    blur_all(page)
                    r = row(page, t)
                    tb = r.locator("[data-act=tick]").bounding_box()
                    bb = r.locator(".t").bounding_box()
                    assert tb["x"] >= bb["x"] + bb["width"] - 1, f"tick not right of text: {tb} {bb}"
                    # short list sits right above the add box, far from the title
                    items = page.locator("#items .row")
                    last = items.last.bounding_box()
                    dock_top = page.locator(".dock").bounding_box()["y"]
                    title = page.locator("#list-sub").bounding_box()
                    box = page.locator("#items").bounding_box()
                    gap = dock_top - (box["y"] + box["height"])  # items end incl. the Done header
                    if items.count() < 6:
                        assert 0 <= gap < 50, f"last row not near add box: gap {gap}"
                        assert box["y"] - (title["y"] + title["height"]) > 100, "list not away from title"
                    # ticking still works in both modes
                    r.locator("[data-act=tick]").click()
                    assert wait_for(lambda: (api.item(t) or {}).get("done"), what="done in one-hand mode")
                    # laptop width: circle still right of text
                    page.set_viewport_size({"width": 1280, "height": 800})
                    page.wait_for_timeout(200)
                    row_ = page.locator("#items .row").first
                    tb = row_.locator("[data-act=tick]").bounding_box()
                    bb = row_.locator(".t").bounding_box()
                    assert tb["x"] >= bb["x"] + bb["width"] - 1, "laptop: tick not right of text"
                    page.set_viewport_size({"width": 390, "height": 844})
                    # turning both off restores the normal layout
                    page.evaluate("localStorage.setItem('todo-prefs', JSON.stringify({}))")
                    safe_reload(page)
                    open_list(page, "Inbox")
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=onehand]")
                    for k in ("tickRight", "bottomList"):
                        page.locator(f"#dlg-sub [data-pref={k}] [data-v=true]").click()
                        page.locator(f"#dlg-sub [data-pref={k}] [data-v=false]").click()
                        assert prefs(k) is False, k
                    assert page.evaluate("!document.documentElement.classList.contains('tick-right') && !document.documentElement.classList.contains('bottom-list')")
                    page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                    tb = page.locator("#items .row [data-act=tick]").first.bounding_box()
                    bb = page.locator("#items .row .t").first.bounding_box()
                    assert tb["x"] < bb["x"], "tick should be left again"
                    # untick in normal mode: ticking works
                    page.locator("#items [data-act=done-toggle]").click()
                    row(page, t).locator("[data-act=tick]").click()
                    assert wait_for(lambda: not (api.item(t) or {}).get("done", True), what="untick in normal mode")
                finally:
                    page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")
                    page.evaluate("localStorage.removeItem('todo-prefs')")
                    page.set_viewport_size({"width": 390, "height": 844})
                    safe_reload(page)
                    open_list(page, shop)

            check("settings: circle on the right, tasks at the bottom", one_hand_prefs)

            def quick_add():
                inp = page.locator("#add-input")
                dlg = page.locator("#dlg-quick")
                blur_all(page)
                expect(inp).to_be_hidden()
                expect(page.locator("#add-open")).to_be_visible()
                page.keyboard.press("q")
                expect(dlg).to_be_visible()
                expect(inp).to_be_focused()
                expect(inp).to_have_value("")  # the q is not typed
                page.keyboard.type("quick x")
                page.keyboard.press("Escape")
                expect(dlg).to_be_hidden()
                expect(inp).to_be_hidden()
                expect(inp).to_have_value("")  # Esc clears the field
                page.keyboard.press("Control+q")
                expect(dlg).to_be_hidden()
                # button opens it; a click on the dimmed backdrop closes it
                page.click("#add-open")
                expect(inp).to_be_focused()
                page.mouse.click(5, 5)
                expect(dlg).to_be_hidden()
                # Enter adds and keeps the window open and focused for the next item
                add(page, f"quick a {tag}", keep_open=True)
                add(page, f"quick b {tag}", keep_open=True)
                expect(dlg).to_be_visible()
                page.keyboard.press("Escape")
                expect(dlg).to_be_hidden()
                for t in (f"quick a {tag}", f"quick b {tag}"):  # tick them so the list stays short
                    row(page, t).locator(".tick").click()
                    expect(page.locator("#items > .row, #items section .row", has=page.locator(".t", has_text=t))).to_have_count(0)
                # q inside a sheet does not open it
                open_menu(page)
                page.keyboard.press("q")
                expect(dlg).to_be_hidden()
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-lists")).not_to_be_visible()

            check("quick add: q opens, Esc closes", quick_add)

            def quick_add_touch():
                tctx = p.chromium.launch_persistent_context(
                    tempfile.mkdtemp(), headless=not a.headed, viewport={"width": 390, "height": 844},
                    has_touch=True, is_mobile=True)
                try:
                    tp = tctx.new_page()
                    login(tp, base, a.user, a.password)
                    expect(tp.locator("#add-input")).to_be_visible()
                    expect(tp.locator("#add-open")).to_be_hidden()
                finally:
                    tctx.close()

            check("quick add: field always visible on touch", quick_add_touch)

            def add_wrap():
                long = f"wrap {tag} " + "long words keep going on @store #list tomorrow " * 4
                probe = """() => { const i = document.querySelector('#add-input'), o = document.querySelector('#add-hl-in').parentElement;
                  const f = i.closest('.add-field');
                  return { h: i.offsetHeight, hl: o.offsetHeight, fh: f.offsetHeight,
                           x: i.scrollWidth <= i.clientWidth + 1, doc: document.documentElement.scrollWidth <= innerWidth + 1,
                           sc: i.scrollHeight, ch: i.clientHeight }; }"""
                def run(pg, shot):
                    inp = pg.locator("#add-input")
                    inp.focus()
                    h0 = pg.evaluate(probe)["h"]
                    pg.fill("#add-input", long)
                    m = pg.evaluate(probe)
                    assert m["h"] > h0 + 20, f"add field did not grow: {h0} -> {m['h']}"
                    assert m["x"] and m["doc"], f"horizontal overflow: {m}"
                    assert m["hl"] == m["h"] and m["fh"] == m["h"] + 2, f"overlay/field mismatch: {m}"
                    assert m["h"] <= 130, f"not capped: {m}"
                    pg.screenshot(path=shot)
                    # pasted line breaks become spaces
                    pg.evaluate("(() => { const e = document.querySelector('#add-input'); e.value = 'a\\nb'; e.dispatchEvent(new Event('input', {bubbles: true})); })()")
                    expect(inp).to_have_value("a b")
                    plain = f"wrap {tag} " + "long words keep going on and on " * 6
                    pg.fill("#add-input", plain)
                    pg.press("#add-input", "Enter")
                    expect(inp).to_have_value("")
                    assert pg.evaluate(probe)["h"] <= h0 + 2, "field did not shrink back"
                    r = row(pg, plain.strip())
                    expect(r).to_have_count(1)
                    pg.evaluate("document.activeElement?.blur(); document.getElementById('dlg-quick')?.close()")
                    r.locator(".tick").click()
                blur_all(page)
                page.keyboard.press("q")
                expect(page.locator("#dlg-quick")).to_be_visible()
                run(page, "/tmp/claude-1001/-data-projects-todo/2fe65bc2-b593-4bce-8b4b-dc5a821bfaa7/scratchpad/wrap-laptop.png")
                page.evaluate("document.getElementById('dlg-quick')?.close()")
                tctx = p.chromium.launch_persistent_context(
                    tempfile.mkdtemp(), headless=not a.headed, viewport={"width": 390, "height": 844},
                    has_touch=True, is_mobile=True)
                try:
                    tp = tctx.new_page()
                    login(tp, base, a.user, a.password)
                    run(tp, "/tmp/claude-1001/-data-projects-todo/2fe65bc2-b593-4bce-8b4b-dc5a821bfaa7/scratchpad/wrap-phone.png")
                finally:
                    tctx.close()

            check("add field: long text wraps, grows, Enter adds one line (phone and quick-add)", add_wrap)

            def mini_menu():
                blur_all(page)
                page.set_viewport_size({"width": 390, "height": 250})  # short screen: the list scrolls
                page.locator("#scroll").evaluate("e => e.scrollTop = 400")
                expect(page.locator("#mini")).to_have_class("mini on")
                page.click("#mini")
                expect(page.locator("#dlg-lists")).to_be_visible()
                page.locator("#dlg-lists .menu-li", has_text="Inbox").locator(".menu-btn").click()
                expect(page.locator("#list-name")).to_have_text("Inbox")
                page.set_viewport_size({"width": 390, "height": 844})
                open_list(page, shop)

            check("compact title bar also opens the menu", mini_menu)

            def pin_lists():
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)
                open_list(page, shop)
                sheet = page.locator("#dlg-lists")
                kept = "#menu-lists .menu-li:has(.pinbtn)"

                def menu():
                    open_menu(page)
                    expect(page.locator("#menu-lists")).to_be_visible()
                    page.wait_for_timeout(500)  # sheet-in animation

                def names():
                    return [t.split("\n")[0].strip() for t in page.locator(kept + " .name").all_inner_texts()]

                menu()
                order = names()
                assert shop in order and len(order) >= 2, order
                assert "Inbox" not in order and "Tasks" not in order and "Single task" not in order, order
                # pin one list into the bottom bar as a sixth slot, then unpin it again
                victim = next(n for n in order if n != shop)
                row_v = page.locator(kept, has=page.locator(".name", has_text=victim)).first
                row_v.locator(".pinbtn").click()
                expect(row_v.locator(".pinbtn")).to_have_attribute("aria-pressed", "true")
                expect(sheet).to_be_visible()  # re-rendered in place, sheet stays open
                expect(page.locator("#tabs .tab-t")).to_have_text(["Inbox", "Today", "Next", "Projects", victim, "Lists"])
                row_v.locator(".pinbtn").click()
                expect(page.locator("#tabs .tab-t")).to_have_text(["Inbox", "Today", "Next", "Projects", "Lists"])
                page.keyboard.press("Escape")
                # reorder: drag the first handle below the second row; the sheet itself must not move
                menu()
                sheet_y = sheet.bounding_box()["y"]
                g = page.locator(kept + " .grip").nth(0).bounding_box()
                r2 = page.locator(kept).nth(1).bounding_box()
                x, y = g["x"] + g["width"] / 2, g["y"] + g["height"] / 2
                page.mouse.move(x, y)
                page.mouse.down()
                page.mouse.move(x, y + (r2["y"] + r2["height"] - y) / 2, steps=5)
                assert sheet.evaluate("e => e.style.transform") == "", "sheet moved while dragging a handle"
                assert sheet.bounding_box()["y"] == sheet_y, (sheet.bounding_box()["y"], sheet_y)
                page.mouse.move(x, r2["y"] + r2["height"] - 4, steps=5)
                page.mouse.up()
                want = [order[1], order[0], *order[2:]]
                expect(page.locator(kept + " .name")).to_have_text(want)
                expect(sheet).to_be_visible()
                page.keyboard.press("Escape")
                page.wait_for_timeout(1500)  # let the sync settle
                safe_reload(page)
                menu()
                expect(page.locator(kept + " .name")).to_have_text(want)
                page.keyboard.press("Escape")
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)

            check("list menu: pin a list to the bottom bar and reorder kept lists", pin_lists)

            def fixed_order():
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)
                open_list(page, shop)
                open_menu(page)
                page.wait_for_timeout(500)  # sheet-in animation
                li = page.locator("#menu-lists .menu-li")
                fixed = page.locator("#menu-lists .menu-li:has([data-fgrip]) .name")
                names = fixed.all_inner_texts()
                assert sorted(names) == ["Focus", "Inbox", "Next", "Projects", "Today"], names
                for gone in ("Waiting", "Someday", "Tasks", "Single task", "Next actions"):
                    expect(page.locator("#menu-lists .menu-li .name", has_text=re.compile(f"^{gone}$"))).to_have_count(0)
                expect(page.locator("#menu-lists .plabel")).to_have_text("Lists")

                def drag(grip, dy):
                    g = grip.bounding_box()
                    x, y = g["x"] + g["width"] / 2, g["y"] + g["height"] / 2
                    page.mouse.move(x, y)
                    page.mouse.down()
                    page.mouse.move(x, y + dy, steps=6)
                    page.mouse.up()

                # a kept list dragged far above the divider stays in its group
                before = page.locator("#menu-lists .menu-li .name").all_inner_texts()
                drag(page.locator("#menu-lists .menu-li:has(.pinbtn) .grip").nth(0), -400)
                page.wait_for_timeout(300)
                expect(page.locator("#menu-lists .menu-li .name")).to_have_text(before)
                # the second fixed row moves above the first
                h0 = li.nth(0).bounding_box()["height"]
                drag(page.locator("#menu-lists [data-fgrip]").nth(1), -h0)
                want = [names[1], names[0], *names[2:]]
                expect(fixed).to_have_text(want)
                page.keyboard.press("Escape")
                safe_reload(page)
                open_menu(page)
                expect(fixed).to_have_text(want)
                page.keyboard.press("Escape")
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)

            def fixed_focus_waiting():
                # hide Focus from its list menu in the sidebar; show it again in Settings > Lists
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    side = page.locator("#side-lists .menu-li", has=page.locator(".name", has_text="Focus"))
                    side.first.click(button="right")
                    page.locator(".ctxm-item", has_text="Hide Focus").click()
                    expect(side).to_have_count(0)
                    open_menu(page)
                    page.locator("#dlg-lists [data-act=settings]").click()
                    page.click("#dlg-sub [data-page=lists]")
                    page.locator("#dlg-sub [data-screen-set=focus_on] [data-v=true]").click()
                    esc_all(page)
                    expect(side).to_have_count(1)
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)

            check("list menu: Today, Inbox and the other screens reorder among themselves", fixed_order)
            check("list menu: Focus can be hidden and shown again", fixed_focus_waiting)

            def fixed_chips():
                blur_all(page)
                expect(page.locator("#chips")).to_be_hidden()
                expect(page.locator(".add-btn")).to_be_hidden()
                expect(page.locator("#settings-btn")).to_be_visible()
                open_add(page)
                expect(page.locator(".add-btn")).to_be_hidden()  # no text yet
                expect(page.locator("#chips")).to_be_hidden()
                fill_add(page, "x")
                chips = page.locator("#chips .chip")
                expect(chips).to_have_text(["dm", "Lidl", "Hofer", "Spar", "Mercator", "More…"])
                expect(page.locator(".add-btn")).to_be_visible()
                expect(page.locator("#settings-btn")).to_be_visible()
                fill_add(page, "")

            check("shopping dock: no chips/send when idle; chips when focused, send only with text; avatar stays", fixed_chips)

            bread = f"bread {tag}"

            def bread_lidl():
                fill_add(page, f"{bread} @lidl")
                submit_add(page)
                grp = page.locator("section.group[data-store=Lidl]")
                expect(grp.locator(".ghead")).to_contain_text("Lidl")
                expect(grp.locator(".t", has_text=bread)).to_be_visible()
                it = wait_for(lambda: api.item(bread), what="bread on server")
                assert it["store"] == "Lidl", it

            check("add 'bread @lidl' lands under Lidl", bread_lidl)

            def live_update():
                # A change made through the HTTP API by another session shows without reload or action.
                other = Api(a.base, a.user, a.password)
                lists = other.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []}).json()["lists"]
                lid = next(l["id"] for l in lists if l["name"] == shop)
                text = f"live {tag}"
                other.c.post("/api/items", json={"id": str(uuid.uuid4()), "list_id": lid, "text": text}).raise_for_status()
                expect(page.locator(".t", has_text=text)).to_be_visible(timeout=3000)

            check("live update: a change from another session appears within 3 s", live_update)

            def chip_and_memory():
                # tapping the Lidl chip applies it to the next item; memory pre-selects for known text
                fill_add(page, f"butter {tag}")
                page.click("#chips .chip[data-store=Lidl]")
                expect(page.locator("#chips .chip[data-store=Lidl]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#add-input")).to_be_focused()
                add(page, f"butter {tag}")
                expect(page.locator("section.group[data-store=Lidl] .t", has_text=f"butter {tag}")).to_be_visible()
                fill_add(page, f"butter {tag}")
                page.click("#chips .chip[data-store=Lidl]")
                expect(page.locator("#chips .chip[data-store=Lidl]")).to_have_attribute("aria-pressed", "false")

            check("store chip selects store for next item", chip_and_memory)

            def remembered_chip():
                name = f"mem {tag}"
                fill_add(page, name)
                page.click("#chips .chip[data-store=Hofer]")
                add(page, name)
                hofer = page.locator("#chips .chip[data-store=Hofer]")
                fill_add(page, name)
                expect(hofer).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#add-hint")).to_have_text("@ Hofer")
                fill_add(page, "")
                expect(page.locator("#chips")).to_be_hidden()
                fill_add(page, name)
                submit_add(page)
                wait_for(lambda: sum(1 for i in api.items() if i["text"] == name and i["store"] == "Hofer") == 2,
                         what="second item under Hofer")
                # opt out by tapping the highlighted chip
                fill_add(page, name)
                expect(hofer).to_have_attribute("aria-pressed", "true")
                hofer.click()
                expect(hofer).to_have_attribute("aria-pressed", "false")
                expect(page.locator("#add-hint")).to_be_hidden()
                submit_add(page)
                wait_for(lambda: sum(1 for i in api.items() if i["text"] == name and not i["store"]) == 1,
                         what="item without store")

            check("remembered store chip is highlighted; tap opts out", remembered_chip)

            def partial_store():
                lidl = page.locator("#chips .chip[data-store=Lidl]")
                hofer = page.locator("#chips .chip[data-store=Hofer]")
                fill_add(page, f"leeks {tag} @ho")
                expect(hofer).to_be_visible()
                expect(lidl).to_have_count(0)
                fill_add(page, f"leeks {tag} @")
                expect(lidl).to_be_visible()
                expect(hofer).to_be_visible()
                fill_add(page, f"leeks {tag} @ho")
                hofer.click()
                expect(page.locator("#add-input")).to_have_value(f"leeks {tag}")
                expect(hofer).to_have_attribute("aria-pressed", "true")
                expect(lidl).to_be_visible()
                fill_add(page, f"leeks {tag} @ho ")
                expect(lidl).to_be_visible()
                hofer.click()  # leave no chip selected
                fill_add(page, "")

            check("partial @word filters store chips; tap completes it", partial_store)

            def bare_store():
                lidl = page.locator("#chips .chip[data-store=Lidl]")
                hofer = page.locator("#chips .chip[data-store=Hofer]")
                sug_hofer = page.locator("#sug .sug-b[data-sug=Hofer]")
                fill_add(page, f"leeks {tag} ho")
                expect(sug_hofer).to_be_visible()  # the matching store is in the suggestion row, not twice
                expect(hofer).to_have_count(0)
                expect(lidl).to_have_count(0)
                fill_add(page, f"leeks {tag} h")  # one letter: no filtering
                expect(lidl).to_be_visible()
                fill_add(page, f"leeks {tag} ho")
                sug_hofer.click()
                expect(page.locator("#add-input")).to_have_value(f"leeks {tag}")
                expect(hofer).to_have_attribute("aria-pressed", "true")
                expect(lidl).to_be_visible()
                hofer.click()  # leave no chip selected
                fill_add(page, "")

            check("store name without @ filters store chips; tap takes the word", bare_store)

            def multi_store():
                name = f"carrots {tag}"
                fill_add(page, f"{name} @lidl @hofer")
                submit_add(page)
                blur_all(page)
                it = wait_for(lambda: api.item(name), what="carrots on server")
                assert it["store"] == "Lidl, Hofer", it
                rows = page.locator(".row", has=page.locator(".t", has_text=name))
                expect(rows).to_have_count(2)
                expect(page.locator("section.group[data-store=Lidl] .t", has_text=name)).to_be_visible()
                expect(page.locator("section.group[data-store=Hofer] .t", has_text=name)).to_be_visible()
                for scheme in ("light", "dark"):
                    page.emulate_media(color_scheme=scheme)
                    page.wait_for_timeout(300)
                    page.screenshot(path=f"web/tests/screenshots/multi-store-{scheme}.png")
                page.emulate_media(color_scheme=None)
                # chips are multi-select: remembered text pre-selects both
                fill_add(page, name)
                expect(page.locator("#chips .chip[data-store=Lidl]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#chips .chip[data-store=Hofer]")).to_have_attribute("aria-pressed", "true")
                fill_add(page, "")
                blur_all(page)
                # tick under Lidl: the one item is done everywhere
                page.locator("section.group[data-store=Lidl] .row", has=page.locator(".t", has_text=name)).locator("[data-act=tick]").click()
                wait_for(lambda: api.item(name)["done"], what="carrots done")
                expect(page.locator("section.group[data-store=Lidl] .row", has=page.locator(".t", has_text=name))).to_have_count(0)
                expect(page.locator("section.group[data-store=Hofer] .row", has=page.locator(".t", has_text=name))).to_have_count(0)

            check("several stores: item under each group, tick affects both", multi_store)

            def tick():
                row(page, bread).locator(".tick").click()
                page.click("[data-act=done-toggle]")
                expect(page.locator(".done-card .t", has_text=bread)).to_be_visible()
                assert wait_for(lambda: (api.item(bread) or {}).get("done"), what="done on server")

            check("tick done -> Done section and server", tick)

            def offline():
                page.evaluate("navigator.serviceWorker.ready.then(() => navigator.serviceWorker.controller ? 1 : new Promise(r => navigator.serviceWorker.addEventListener('controllerchange', r)))")
                text = f"offline milk {tag}"
                ctx.set_offline(True)
                # Also block API calls the service worker might make (offline emulation may not cover it).
                ctx.route("**/api/**", lambda route: route.abort("internetdisconnected"))
                add(page, text)
                expect(row(page, text)).to_have_class("row pending")
                # the row shows at once; the durable write to the phone's database comes a moment later, and closing the page before it loses the task
                wait_for(lambda: page.evaluate(STORED, text)["outbox"], what="offline task written to the outbox")
                page.close()
                p2 = ctx.new_page()
                p2.goto(base)
                expect(row(p2, text)).to_be_visible()
                expect(row(p2, text)).to_have_class("row pending")
                expect(p2.locator("#settings-btn")).to_have_attribute("data-state", "off")
                assert api.item(text) is None, "item reached server while offline"
                ctx.unroute("**/api/**")
                ctx.set_offline(False)
                assert wait_for(lambda: api.item(text), timeout=20, what="offline item on server")
                synced(p2, text)
                return p2

            holder = {}
            check("offline add survives reload, syncs when online", lambda: holder.setdefault("p", offline()))
            page = holder.get("p", page)  # (absent when --only skipped the check)

            rem_text = f"remind task {tag}"

            def reminder_set_and_persist():
                open_list(page, "Inbox")
                add(page, rem_text)
                synced(page, rem_text)
                row(page, rem_text).locator("[data-act=edit]").click()
                expect(page.locator("#dlg-edit [data-chip=remind] .sc-label")).to_have_text("Remind")
                page.click("#dlg-edit [data-chip=remind]")
                page.click("#dlg-edit [data-pick=tomorrow]")
                expect(page.locator("#dlg-edit [data-chip=remind] .sc-label")).to_have_text("Tomorrow 9:00")
                page.click("#dlg-edit button[type=submit]")
                expect(row(page, rem_text).locator(".meta .remind")).to_have_text("Tomorrow 9:00")
                # headless Chromium cannot grant notifications: the reminder is kept and the user is told
                expect(page.locator("#toast")).to_contain_text("notifications are off", timeout=10000)
                it = wait_for(lambda: (api.item(rem_text) or {}).get("remind_at"), what="remind_at on server")
                assert it.endswith("Z"), it
                safe_reload(page)
                expect(row(page, rem_text).locator(".meta .remind")).to_have_text("Tomorrow 9:00")
                synced(page, rem_text)

            check("set 'Tomorrow 9:00' reminder: meta shows it, survives reload, on server", reminder_set_and_persist)

            def postpone_sheet():
                inbox_id = api.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []}).json()["inbox_id"]
                pp_text = f"postpone task {tag}"
                item_id = str(uuid.uuid4())
                late = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
                api.c.post("/api/items", json={"id": item_id, "list_id": inbox_id, "text": pp_text, "remind_at": late}).raise_for_status()
                safe_reload(page)
                open_list(page, "Inbox")
                bell = row(page, pp_text).locator(".meta .remind.late")
                expect(bell).to_be_visible()
                bell.click()
                expect(page.locator("#dlg-edit")).not_to_be_visible()  # the bell does not open the edit sheet
                expect(page.locator("#dlg-lists .pp-title")).to_have_text(pp_text)
                for key in ("30m", "1h", "3h", "tomorrow", "pick"):
                    expect(page.locator(f"#postpone-menu [data-postpone='{key}']")).to_be_visible()
                page.click("#postpone-menu [data-postpone='1h']")
                expect(page.locator("#toast")).to_contain_text("Reminder")
                expect(row(page, pp_text).locator(".meta .remind.late")).to_have_count(0)
                assert not (api.item(pp_text) or {}).get("done")

                def ahead():
                    r = (api.item(pp_text) or {}).get("remind_at")
                    if not r:
                        return None
                    mins = (datetime.datetime.fromisoformat(r.replace("Z", "+00:00")) - datetime.datetime.now(datetime.timezone.utc)).total_seconds() / 60
                    return 55 < mins < 65 and r
                assert wait_for(ahead, what="remind_at about 1 h ahead on server")
                # Undo puts the old (fired) reminder back
                page.click("#toast button")
                expect(row(page, pp_text).locator(".meta .remind.late")).to_be_visible()
                api.c.delete(f"/api/items/{item_id}")
                safe_reload(page)

            check("postpone sheet: tap late bell, In 1 hour moves remind_at", postpone_sheet)

            def notification_link():
                inbox_id = api.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []}).json()["inbox_id"]
                now = datetime.datetime.now(datetime.timezone.utc)
                late_id, soon_id = str(uuid.uuid4()), str(uuid.uuid4())
                late_text, soon_text = f"link late {tag}", f"link soon {tag}"
                fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
                api.c.post("/api/items", json={"id": late_id, "list_id": inbox_id, "text": late_text, "remind_at": fmt(now - datetime.timedelta(minutes=5))}).raise_for_status()
                api.c.post("/api/items", json={"id": soon_id, "list_id": inbox_id, "text": soon_text, "remind_at": fmt(now + datetime.timedelta(hours=2))}).raise_for_status()
                base = page.url.split("?")[0].split("#")[0]
                # fired reminder: the postpone sheet for that task
                page.goto(f"{base}?list={inbox_id}&item={late_id}")
                expect(page.locator("#dlg-lists .pp-title")).to_have_text(late_text)
                expect(row(page, late_text)).to_be_in_viewport()
                assert "item=" not in page.url and "list=" not in page.url, page.url
                # dismiss by Escape, by the back gesture and by "Not now"; it must not come back, also not after a reload
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                history_settled(page)
                safe_reload(page)
                expect(row(page, late_text)).to_be_visible()
                page.wait_for_timeout(1000)
                expect(page.locator("dialog[open]")).to_have_count(0)
                page.click(f'.row:has-text("{late_text}") .t')  # the task text opens the edit sheet, not the postpone sheet
                expect(page.locator("#dlg-edit")).to_be_visible()
                esc_all(page)
                page.goto(f"{base}?list={inbox_id}&item={late_id}")
                expect(page.locator("#dlg-lists .pp-title")).to_have_text(late_text)
                page.go_back()
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                page.goto(f"{base}?list={inbox_id}&item={late_id}")
                page.click("#dlg-lists [data-postpone=close]")
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                history_settled(page)
                # app already open (service worker message path)
                page.evaluate("(a) => navigator.serviceWorker.dispatchEvent(new MessageEvent('message', {data: {type: 'open-list', list_id: a[0], item_id: a[1]}}))", [inbox_id, late_id])
                expect(page.locator("#dlg-lists .pp-title")).to_have_text(late_text)
                page.go_back()
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                page.wait_for_timeout(1000)
                expect(page.locator("dialog[open]")).to_have_count(0)
                # not fired (or already postponed): the task's edit sheet
                page.goto(f"{base}?list={inbox_id}&item={soon_id}")
                expect(page.locator("#dlg-edit")).to_be_visible()
                expect(page.locator("#dlg-edit")).to_contain_text(soon_text)
                esc_all(page)
                for i in (late_id, soon_id):
                    api.c.delete(f"/api/items/{i}")
                page.goto(base)

            check("notification link opens the task itself", notification_link)

            def snooze_setting():
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                page.click("#dlg-sub [data-page=reminders]")
                seg = page.locator("#dlg-sub [data-pref=snoozeMin]")
                expect(seg.locator("[data-v='60']")).to_have_attribute("aria-pressed", "true")
                seg.locator("[data-v='30']").click()
                expect(seg.locator("[data-v='30']")).to_have_attribute("aria-pressed", "true")
                kv = lambda: page.evaluate("""() => new Promise((res) => { const r = indexedDB.open('todo'); r.onsuccess = () => { const g = r.result.transaction('kv').objectStore('kv').get('snooze_min'); g.onsuccess = () => res(g.result); }; })""")
                assert wait_for(lambda: kv() == 30, what="snooze_min stored in IndexedDB")
                seg.locator("[data-v='60']").click()
                assert wait_for(lambda: kv() == 60, what="snooze_min back to 60")
                esc_all(page)
                page.evaluate("document.querySelectorAll('dialog[open]').forEach((d) => d.close())")

            check("settings: snooze button choice is stored for the service worker", snooze_setting)

            def notifications_menu_line():
                open_menu(page)
                expect(page.locator("#notif-status")).to_contain_text("Notifications:")
                page.keyboard.press("Escape")

            check("menu shows a Notifications line", notifications_menu_line)

            def reminder_cleared():
                row(page, rem_text).locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-clear=remind]")
                expect(page.locator("#dlg-edit [data-chip=remind] .sc-label")).to_have_text("Remind")
                page.click("#dlg-edit button[type=submit]")
                expect(row(page, rem_text).locator(".meta .remind")).to_have_count(0)
                assert wait_for(lambda: (api.item(rem_text) or {}).get("remind_at") is None, what="remind_at cleared")
                open_list(page, shop)

            check("clear reminder", reminder_cleared)

            def reminder_by_email():
                assert api.c.get("/api/me").json()["email_enabled"], "start the server with TODO_SMTP_HOST=127.0.0.1 (see the top of this file)"
                open_list(page, "Inbox")
                row(page, rem_text).locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-chip=remind]")
                page.click("#dlg-edit [data-pick=tomorrow]")
                page.click("#dlg-edit [data-chip=remind]")
                # no address yet: the switch explains and leads to Settings
                page.click("#dlg-edit [data-pick=email]")
                expect(page.locator("#dlg-edit [data-hint=email]")).to_be_visible()
                expect(page.locator("#dlg-edit [data-mail=on]")).to_have_count(0)
                page.click("#dlg-edit [data-act=email-settings]")
                expect(page.locator("#dlg-sub input[name=email]")).to_be_visible()
                page.fill("#dlg-sub input[name=email]", "ana@example.com")
                page.fill("#dlg-sub input[name=password]", a.password)
                page.click("#dlg-sub .email-form button[type=submit]")
                expect(page.locator("#dlg-sub [data-msg=email]")).to_have_text("Saved.")
                me = api.c.get("/api/me").json()
                assert me["email"] == "ana@example.com" and me["email_enabled"], me
                page.keyboard.press("Escape")
                esc_all(page)
                # with an address the switch turns on; the chip and the row show the marker
                row(page, rem_text).locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-chip=remind]")
                page.click("#dlg-edit [data-pick=tomorrow]")
                page.click("#dlg-edit [data-chip=remind]")
                page.click("#dlg-edit [data-pick=email]")
                expect(page.locator("#dlg-edit [data-pick=email]")).to_have_attribute("aria-checked", "true")
                page.click("#dlg-edit [data-chip=remind]")  # close the picker
                expect(page.locator("#dlg-edit [data-chip=remind] [data-mail=on]")).to_be_visible()
                page.click("#dlg-edit button[type=submit]")
                expect(row(page, rem_text).locator(".meta .remind [data-mail=on]")).to_be_visible()
                assert wait_for(lambda: (api.item(rem_text) or {}).get("remind_email") is True, what="remind_email on server")
                safe_reload(page)
                expect(row(page, rem_text).locator(".meta .remind [data-mail=on]")).to_be_visible()
                synced(page, rem_text)
                # clearing the reminder clears the flag
                row(page, rem_text).locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-clear=remind]")
                page.click("#dlg-edit button[type=submit]")
                assert wait_for(lambda: (api.item(rem_text) or {}).get("remind_email") is False, what="remind_email cleared")
                open_list(page, shop)

            check("reminder 'Also by email': set address in Settings, switch, marker, on server", reminder_by_email)

            def move_item(pg, text, list_name):
                expect(pg.locator("#toast")).to_be_hidden(timeout=6000)
                row(pg, text).locator("[data-act=edit]").click()
                pg.click("#dlg-edit [data-chip=list]")
                pg.locator("#dlg-edit .sp-list", has_text=list_name).first.click()
                expect(pg.locator("#dlg-edit [data-chip=list] .sc-label")).to_have_text(list_name)
                pg.click("#dlg-edit button[type=submit]")
                expect(pg.locator("#toast")).to_contain_text(f"Moved to {list_name}")

            def chip_tomorrow():
                open_list(page, "Inbox")
                text = f"chip due {tag}"
                open_add(page)
                fill_add(page, text)
                expect(page.locator("#chips [data-task=today]")).to_be_visible()
                page.click("#chips [data-task=tomorrow]")
                expect(page.locator("#chips [data-task=tomorrow]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#add-input")).to_be_focused()
                submit_add(page)
                expect(row(page, text).locator(".meta")).to_contain_text("Tomorrow")
                want = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
                assert wait_for(lambda: (api.item(text) or {}).get("due") == want, what=f"due {want} on server")
                expect(page.locator("#chips [data-task=tomorrow]")).to_have_attribute("aria-pressed", "false")

            check("tasks chips: type + Tomorrow + Enter sets due", chip_tomorrow)

            def nl_date_submit():
                text = f"Call mum {tag}"
                open_add(page)
                fill_add(page, f"{text} tomorrow at 9")
                expect(page.locator("#add-hl-in mark")).to_have_text("tomorrow at 9")
                expect(page.locator("#chips [data-task=tomorrow]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#chips [data-task=remind]")).to_contain_text("Tomorrow 9:00")
                submit_add(page)
                expect(row(page, text).locator(".meta .remind")).to_have_text("Tomorrow 9:00")
                want = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()

                def ok():
                    it = api.item(text)
                    return it and it["due"] == want and it["remind_at"]

                assert wait_for(ok, what="parsed due + remind on server")
                local = datetime.datetime.fromisoformat(api.item(text)["remind_at"].replace("Z", "+00:00")).astimezone()
                assert (local.hour, local.minute) == (9, 0), local
                expect(page.locator("#add-hl-in mark")).to_have_count(0)

            check("tasks: 'tomorrow at 9' fills chips and is stripped on submit", nl_date_submit)

            def nl_date_drop():
                text = f"Visit friday club {tag}"
                fill_add(page, text)
                expect(page.locator("#add-hl-in mark")).to_have_text("friday")
                date_chip = page.locator("#chips [data-task=due], #chips [data-task=today][aria-pressed=true], #chips [data-task=tomorrow][aria-pressed=true]")
                expect(date_chip).to_have_count(1)  # "friday" is Tomorrow on a Thursday, Today on a Friday
                date_chip.click()
                expect(page.locator("#add-hl-in mark")).to_have_count(0)
                expect(date_chip).to_have_count(0)
                page.press("#add-input", "End")
                page.type("#add-input", "!")  # text elsewhere changes: still dropped
                expect(page.locator("#add-hl-in mark")).to_have_count(0)
                submit_add(page)
                expect(row(page, text + "!")).to_be_visible()
                assert wait_for(lambda: (api.item(text + "!") or {}).get("due") is None and api.item(text + "!"), what="no due")

            check("tasks: dropping a parsed date keeps the phrase as text", nl_date_drop)

            def chip_remind():
                text = f"chip remind {tag}"
                fill_add(page, text)
                page.click("#chips [data-task=remind]")
                page.click("#chips [data-remind=tomorrow]")
                expect(page.locator("#chips [data-task=remind]")).to_contain_text("Tomorrow 9:00")
                submit_add(page)
                expect(row(page, text).locator(".meta .remind")).to_have_text("Tomorrow 9:00")
                assert wait_for(lambda: (api.item(text) or {}).get("remind_at"), what="remind_at on server")

            check("tasks chips: Remind quick pick sets reminder", chip_remind)

            def more_sheet():
                text = f"more {tag}"
                fill_add(page, text)
                page.click("#chips [data-more]")
                expect(page.locator("#dlg-edit [name=text]")).to_have_value(text)
                expect(page.locator("#dlg-edit h2")).to_have_count(0)
                page.fill("#dlg-edit textarea[name=notes]", "from the sheet")
                page.click("#dlg-edit button[type=submit]")
                expect(row(page, text)).to_be_visible()
                expect(page.locator("#add-input")).to_have_value("")
                assert wait_for(lambda: (api.item(text) or {}).get("notes") == "from the sheet", what="notes on server")

            check("More...: sheet prefilled, Add creates item with notes, add box empty", more_sheet)

            def more_cancel():
                fill_add(page, "keep me")
                page.click("#chips [data-more]")
                page.click("#dlg-edit [data-act=cancel]")
                expect(page.locator("#add-input")).to_have_value("keep me")
                expect(page.locator("#add-input")).to_be_focused()
                page.wait_for_timeout(300)  # the sheet's close event opens the add window once more; let it come first
                fill_add(page, "")
                blur_all(page)

            check("More...: Cancel keeps the typed text", more_cancel)

            def busy_db_add():
                # While a sync holds the database (a large pull), a new item shows at once and is saved once.
                def once(text):
                    wait_for(lambda: (r := page.evaluate(STORED, text))["items"] and r, what="the stored item")
                    r = page.evaluate(STORED, text)
                    assert len(r["items"]) == 1 and r["outbox"] == r["items"], r
                    expect(page.locator(".row .t", has_text=text)).to_have_count(1)

                blur_all(page)
                was = page.locator("#list-name").inner_text()
                open_list(page, "Inbox")
                text = f"busy enter {tag}"
                fill_add(page, text)
                page.evaluate(HOLD_DB, 3000)
                for _ in range(3):
                    page.press("#add-input", "Enter")
                expect(page.locator(".row .t", has_text=text).first).to_be_visible(timeout=1000)
                page.evaluate("document.getElementById('dlg-quick')?.close()")
                once(text)

                text = f"busy sheet {tag}"
                fill_add(page, text)
                page.click("#chips [data-more]")
                expect(page.locator("#dlg-edit [name=text]")).to_have_value(text)
                page.evaluate(HOLD_DB, 3000)
                page.evaluate("() => { const b = document.querySelector('#dlg-edit button[type=submit]'); b.click(); b.click(); b.click(); }")
                expect(page.locator(".row .t", has_text=text).first).to_be_visible(timeout=1000)
                once(text)

                # Subtasks only exist in kept lists now (an Inbox task with steps is a project).
                kept = f"Busy {tag}"
                api.c.post("/api/lists", json={"name": kept, "kind": "tasks"}).raise_for_status()
                safe_reload(page)
                expect(page.locator("#list-name")).not_to_have_text("Lists", timeout=10000)
                open_list(page, kept)
                parent = f"busy parent {tag}"
                add(page, parent)
                text = f"busy sub {tag}"
                row(page, parent).locator("[data-act=edit]").click()
                inp = page.locator("#dlg-edit input.sub-add")
                inp.fill(text)
                page.evaluate(HOLD_DB, 3000)
                inp.press("Enter")
                inp.press("Enter")  # the box is empty again, or (before the fix) still full
                expect(page.locator("#dlg-edit .sub-item", has_text=text)).to_be_visible(timeout=1000)
                esc_all(page)
                once(text)
                blur_all(page)
                open_list(page, was)  # the checks after this one expect the list they had

            check("busy database: Enter, Add sheet and subtask show at once, add once", busy_db_add)

            def sheet_mark_done():
                text = f"sheet done {tag}"
                add(page, text)
                fill_add(page, "x new")
                page.click("#chips [data-more]")
                expect(page.locator("#dlg-edit [data-act=sheet-done]")).to_have_count(0)
                page.click("#dlg-edit [data-act=cancel]")
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                fill_add(page, "")
                blur_all(page)
                page.wait_for_timeout(200)  # closing the sheet gives focus back to the add field, which can reopen quick-add after blur_all
                blur_all(page)
                row(page, text).locator("[data-act=edit]").click()
                btn = page.locator("#dlg-edit [data-act=sheet-done]")
                expect(btn).to_have_text("○Mark done")
                page.fill("#dlg-edit input[name=notes], #dlg-edit textarea[name=notes]", "done note")
                btn.click()
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                assert wait_for(lambda: (api.item(text) or {}).get("done"), what="done on server")
                assert (api.item(text) or {}).get("notes") == "done note"
                page.click("#toast button")
                assert wait_for(lambda: not (api.item(text) or {}).get("done", True), what="toast Undo reopens")
                expect(row(page, text)).to_have_count(1)
                row(page, text).locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-act=sheet-done]")
                assert wait_for(lambda: (api.item(text) or {}).get("done"), what="done again")
                expect(row(page, text)).to_have_count(0)
                if page.locator("[data-act=done-toggle]").count() and not page.locator(".done-card .t", has_text=text).count():
                    page.click("[data-act=done-toggle]")
                row(page, text).locator("[data-act=edit]").click()
                btn = page.locator("#dlg-edit [data-act=sheet-done]")
                expect(btn).to_have_text("↩Undo done")
                btn.click()
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                assert wait_for(lambda: not (api.item(text) or {}).get("done", True), what="undone on server")

            check("sheet: Mark done ticks and closes; Undo done un-ticks; hidden for new", sheet_mark_done)

            def links_short():
                # .invalid hosts never resolve, so the server's title fetch leaves the text alone.
                ctx.route("https://example.com/**", lambda r: r.fulfill(body="<title>x</title>", content_type="text/html"))
                md = f"[Example {tag}](https://example.com/x)"
                bare = f"https://deep.example.invalid/some/very/long/path/{tag}/more"
                for t in (md, bare):
                    fill_add(page, t)
                    page.press("#add-input", "Enter")
                    expect(page.locator("#add-input")).to_have_value("")
                page.evaluate("document.getElementById('dlg-quick')?.close()")
                a1 = page.locator(".row a.lnk", has_text=f"Example {tag}")
                expect(a1).to_have_count(1)
                assert a1.get_attribute("href") == "https://example.com/x"
                assert a1.get_attribute("target") == "_blank" and "noopener" in a1.get_attribute("rel")
                a2 = page.locator(".row a.lnk", has_text="deep.example.invalid")
                expect(a2).to_have_count(1)
                short = a2.text_content()
                assert short.endswith("…") and len(short) < len(bare), short
                assert a2.get_attribute("href") == bare
                with ctx.expect_page() as popup:
                    a1.click()
                assert popup.value.url.startswith("https://example.com/x"), popup.value.url
                popup.value.close()
                page.bring_to_front()
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                expect(page.locator(".row.checked")).to_have_count(0)
                # the sheet shows the raw markdown
                row(page, f"Example {tag}").locator("[data-act=edit]").click(position={"x": 5, "y": 5})
                expect(page.locator("#dlg-edit [name=text]")).to_have_value(md)
                expect(page.locator("#dlg-edit")).to_be_focused()  # for one frame the text field has focus, and Escape only leaves it
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                page.screenshot(path=str(Path(os.environ.get("LINKS_SHOT", tempfile.gettempdir())) / "links-list.png"))

            check("links: clickable and short", links_short)

            def repeating_task():
                text = f"Water plants {tag}"
                # Hold back sync: a server that does not know `repeat` yet would drop it on pull.
                # The client state is what is under test here; the server is checked at the end if it kept the field.
                page.context.route("**/api/sync", lambda route: route.abort())
                fill_add(page, f"{text} every 3 days")
                expect(page.locator("#add-hl-in mark")).to_have_text("every 3 days")
                expect(page.locator("#chips [data-task=repeat]")).to_contain_text("Every 3 days")
                expect(page.locator("#chips [data-task=today]")).to_have_attribute("aria-pressed", "true")
                page.screenshot(path="web/tests/screenshots/repeat-add.png")
                submit_add(page)
                r = row(page, text)
                expect(r.locator(".t")).to_have_text(text)
                expect(r.locator(".meta .rep")).to_have_count(1)
                expect(r.locator(".meta .due").first).to_be_visible()
                before = r.locator(".meta").inner_text()
                # Client state is checked before any sync reload: the server may not know `repeat` yet.
                r.locator("[data-act=tick]").click()
                expect(page.locator("#toast")).to_contain_text("Next:")
                expect(row(page, text)).to_be_visible()
                expect(row(page, text).locator(".meta")).not_to_have_text(before)
                expect(page.locator(".done-card .t", has_text=text)).to_have_count(0)
                want = (datetime.date.today() + datetime.timedelta(days=3)).isoformat()
                expect(row(page, text).locator(".meta .due")).not_to_have_text("Today")
                # Weekly via the edit sheet
                row(page, text).locator("[data-act=edit]").click()
                expect(page.locator("#dlg-edit [data-chip=repeat] .sc-label")).to_have_text("Every 3 days")
                page.click("#dlg-edit [data-chip=repeat]")
                page.click("#dlg-edit [data-pick=w]")
                expect(page.locator("#dlg-edit [data-chip=repeat] .sc-label")).to_contain_text("Weekly")
                page.screenshot(path="web/tests/screenshots/repeat-sheet.png")
                page.click("#dlg-edit button[type=submit]")
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                expect(row(page, text).locator(".meta .rep")).to_have_attribute("title", re.compile("Weekly"))
                page.context.unroute("**/api/sync")
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                open_add(page)
                time.sleep(2)
                it = api.item(text) or {}
                assert not it.get("done"), it
                if it.get("repeat"):  # server knows the field
                    assert it["due"] != datetime.date.today().isoformat(), it
                    assert wait_for(lambda: str((api.item(text) or {}).get("repeat") or "").startswith("w:1"), what="repeat on server")
                else:
                    print("note: server does not store `repeat` yet; server-side checks skipped")

            check("repeating task: add 'every 3 days', tick advances, sheet sets Weekly", repeating_task)

            def sheet_typed_date():
                text = f"sheet date {tag}"
                fill_add(page, text)
                page.click("#chips [data-more]")
                expect(page.locator("#dlg-edit [data-chip=date] .sc-label")).to_have_text("Date")
                page.fill("#dlg-edit [name=text]", f"{text} tomorrow")
                expect(page.locator("#dlg-edit [data-chip=date] .sc-label")).to_have_text("Tomorrow")
                expect(page.locator("#dlg-edit .sh-hl mark")).to_have_text("tomorrow")
                page.click("#dlg-edit button[type=submit]")
                expect(row(page, text)).to_be_visible()
                want = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
                assert wait_for(lambda: (api.item(text) or {}).get("due") == want, what="due from sheet text on server")
                # x on a parser-set chip drops the match and keeps the word in the text
                fill_add(page, text + " b")
                page.click("#chips [data-more]")
                page.fill("#dlg-edit [name=text]", f"{text} b friday")
                expect(page.locator("#dlg-edit [data-chip=date] .sc-label")).not_to_have_text("Date")
                page.click("#dlg-edit [data-clear=date]")
                expect(page.locator("#dlg-edit [data-chip=date] .sc-label")).to_have_text("Date")
                page.click("#dlg-edit button[type=submit]")
                assert wait_for(lambda: (api.item(f"{text} b friday") or {}).get("id"), what="dropped phrase kept in text")
                assert api.item(f"{text} b friday").get("due") is None

            check("sheet: typed date sets chip, highlight, stripped on save; x drops match", sheet_typed_date)

            def sheet_retype_date():
                text = f"sheet redate {tag}"
                fill_add(page, f"{text} tomorrow")
                submit_add(page)
                tom = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
                assert wait_for(lambda: (api.item(text) or {}).get("due") == tom, what="due from add box")
                # opening the sheet and saving without a phrase keeps the saved date
                row(page, text).locator("[data-act=edit]").click()
                expect(page.locator("#dlg-edit [data-chip=date] .sc-label")).not_to_have_text("Date")
                # a new phrase in the text replaces the saved date, then removing it restores it
                page.fill("#dlg-edit [name=text]", f"{text} in 3 days")
                expect(page.locator("#dlg-edit .sh-hl mark")).to_have_text("in 3 days")
                page.fill("#dlg-edit [name=text]", text)
                page.fill("#dlg-edit [name=text]", f"{text} in 3 days")
                page.click("#dlg-edit button[type=submit]")
                want = (datetime.date.today() + datetime.timedelta(days=3)).isoformat()
                assert wait_for(lambda: (api.item(text) or {}).get("due") == want, what="due follows retyped phrase")
                # a repeat phrase sets the repeat; a date picked by hand is kept
                row(page, text).locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-chip=date]")
                page.click("#dlg-edit [data-pick=today]")
                page.fill("#dlg-edit [name=text]", f"{text} every 2 weeks")
                expect(page.locator("#dlg-edit [data-chip=repeat] .sc-label")).to_contain_text("2 weeks")
                page.click("#dlg-edit button[type=submit]")
                today = datetime.date.today().isoformat()
                assert wait_for(lambda: (api.item(text) or {}).get("due") == today, what="hand-picked date kept")
                it = api.item(text) or {}
                if "repeat" in it:
                    assert str(it.get("repeat") or "").startswith("w:2"), it

            check("sheet: retyped phrase re-reads date, hand-picked date kept", sheet_retype_date)

            def multi_select():
                def lpress(text):
                    body = row(page, text).locator(".body")
                    # waits for the row; centred so the dock or a toast can't sit over it
                    body.evaluate("e => e.scrollIntoView({block: 'center'})")
                    body.hover()  # waits until the row is stable, unlike a one-shot bounding_box()
                    page.mouse.down()
                    page.wait_for_timeout(700)
                    page.mouse.up()

                def tap(text):
                    row(page, text).locator(".body").click()

                open_list(page, "Inbox")
                names = {k: f"ms {k} {tag}" for k in "abcdef"}
                for t in names.values():
                    add(page, t)
                    synced(page, t)
                blur_all(page)
                # long-press selects; tap toggles; Escape leaves
                lpress(names["a"])
                expect(row(page, names["a"])).to_have_class(re.compile(r"\bselected\b"))
                expect(page.locator("#sel-n")).to_have_text("1 selected")
                expect(page.locator("dialog[open]")).to_have_count(0)
                tap(names["b"])
                expect(page.locator("#sel-n")).to_have_text("2 selected")
                tap(names["b"])
                expect(page.locator("#sel-n")).to_have_text("1 selected")
                expect(row(page, names["b"])).not_to_have_class(re.compile(r"\bselected\b"))
                page.screenshot(path=str(Path(__file__).parent / "screenshots" / "multi-select-bar.png"))
                page.keyboard.press("Escape")
                expect(page.locator("#selbar")).to_be_hidden()
                expect(row(page, names["a"])).not_to_have_class(re.compile(r"\bselected\b"))
                # Ctrl+click toggles one; Shift+click adds the rows between; neither ticks nor opens a task
                def mclick(text, key):
                    row(page, text).locator(".body").click(modifiers=[key])

                rows = [t for t in page.locator(".row .t").all_inner_texts() if t in names.values()]
                mclick(rows[0], "Control")
                expect(page.locator("#sel-n")).to_have_text("1 selected")
                mclick(rows[2], "Control")
                expect(page.locator("#sel-n")).to_have_text("2 selected")
                expect(row(page, rows[1])).not_to_have_class(re.compile(r"\bselected\b"))
                mclick(rows[4], "Shift")
                expect(page.locator("#sel-n")).to_have_text("4 selected")
                expect(row(page, rows[3])).to_have_class(re.compile(r"\bselected\b"))
                for i in (0, 2, 3, 4):
                    mclick(rows[i], "Control")
                expect(page.locator("#selbar")).to_be_hidden()  # the last one taken out ends it
                page.wait_for_timeout(300)  # its history entry is dropped
                mclick(rows[3], "Shift")
                mclick(rows[1], "Shift")  # upwards
                expect(page.locator("#sel-n")).to_have_text("3 selected")
                expect(page.locator("dialog[open]")).to_have_count(0)
                page.keyboard.press("Escape")
                expect(page.locator("#selbar")).to_be_hidden()
                # bulk done
                lpress(names["a"])
                tap(names["b"])
                if page.viewport_size["width"] < 900:
                    expect(page.locator("#tabs")).to_be_visible()  # the bottom bar stays under the selection bar
                page.click("#selbar [data-sel=done]")
                expect(page.locator("#selbar")).to_be_hidden()
                assert wait_for(lambda: (api.item(names["a"]) or {}).get("done") and (api.item(names["b"]) or {}).get("done"), what="bulk done on server")
                page.click("#toast button")
                assert wait_for(lambda: not (api.item(names["a"]) or {}).get("done") and not (api.item(names["b"]) or {}).get("done"), what="bulk done undone")
                # bulk move to the shopping list
                lpress(names["c"])
                tap(names["d"])
                page.click("#selbar [data-sel=move]")
                page.locator("#sel-move-lists .menu-btn", has=page.locator(".name", has_text=shop)).click()
                expect(page.locator(".row .t", has_text=names["c"])).to_have_count(0)
                shop_id = next(l["id"] for l in api.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []}).json()["lists"] if l["name"] == shop)
                assert wait_for(lambda: (api.item(names["c"]) or {}).get("list_id") == shop_id and (api.item(names["d"]) or {}).get("list_id") == shop_id, what="bulk move on server")
                # bulk delete + undo
                lpress(names["e"])
                tap(names["f"])
                page.click("#selbar [data-sel=delete]")
                expect(page.locator(".row .t", has_text=names["e"])).to_have_count(0)
                expect(page.locator("#toast")).to_contain_text("Deleted 2 items")
                assert wait_for(lambda: api.item(names["e"]) is None and api.item(names["f"]) is None, what="bulk delete on server")
                page.click("#toast button")
                expect(row(page, names["e"])).to_be_visible()
                expect(row(page, names["f"])).to_be_visible()
                assert wait_for(lambda: api.item(names["e"]) and api.item(names["f"]), what="bulk delete undone on server")

            check("multi-select: long-press, toggle, bulk done, move, delete + undo", multi_select)

            def long_toast_one_line():
                t = f"{tag} " + "long title " * 28
                t = t[:300]
                open_list(page, "Inbox")
                add(page, t)
                synced(page, t)
                blur_all(page)
                row(page, t).locator("[data-act=edit]").click()
                page.click("#dlg-edit .sh-del")
                expect(page.locator("#toast")).to_contain_text("Deleted")
                box = "e => { const r = e.getBoundingClientRect(); return {x: r.x, w: r.width, h: r.height}; }"
                b = page.eval_on_selector("#toast", box)
                ub = page.eval_on_selector("#toast button", box)
                vw = page.viewport_size["width"]
                assert b["h"] < 60, b
                assert ub["x"] >= 0 and ub["x"] + ub["w"] <= vw, (ub, vw)
                page.click("#toast button")

            check("toast: a 300-character title stays on one line, Undo in view", long_toast_one_line)

            def shop_more():
                open_list(page, shop)
                fill_add(page, "olives @lidl")
                page.click("#chips [data-more]")
                expect(page.locator("#dlg-edit [name=text]")).to_have_value("olives")
                expect(page.locator("#dlg-edit [data-chip=store] .sc-label")).to_have_text("Lidl")
                page.click("#dlg-edit button[type=submit]")
                expect(row(page, "olives")).to_be_visible()
                page.wait_for_timeout(200)  # closing the sheet can open quick-add again; close it after that
                blur_all(page)

            check("shopping More...: sheet with store, Add", shop_more)

            def sheet_multi_store():
                synced(page, "olives")  # the sync that follows the add re-draws the row; click only after it
                row(page, "olives").locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-chip=store]")
                page.click("#dlg-edit [data-pick=Hofer]")
                expect(page.locator("#dlg-edit [data-pick=Hofer]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#dlg-edit [data-pick=Lidl]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#dlg-edit [data-chip=store] .sc-label")).to_have_text("Lidl, Hofer")
                page.click("#dlg-edit button[type=submit]")
                wait_for(lambda: api.item("olives")["store"] == "Lidl, Hofer", what="olives in two stores")

            check("sheet: store picker is multi-select", sheet_multi_store)

            def sheet_store_new():
                row(page, "olives").locator("[data-act=edit]").click()
                page.click("#dlg-edit [data-chip=store]")
                assert page.locator("#dlg-edit datalist").count() == 0
                box = page.locator("#dlg-edit input[name=store]")
                box.fill("ho")
                expect(page.locator("#dlg-edit [data-pick=Mercator]")).to_have_count(0)
                expect(page.locator("#dlg-edit [data-pick=Hofer]")).to_be_visible()
                box.fill("")
                expect(page.locator("#dlg-edit [data-pick=Mercator]")).to_be_visible()
                box.fill("Zzshop")
                box.press("Enter")
                expect(page.locator("#dlg-edit [data-pick=Zzshop]")).to_have_attribute("aria-pressed", "true")
                expect(page.locator("#dlg-edit [data-chip=store] .sc-label")).to_have_text("Lidl, Hofer, Zzshop")
                page.click("#dlg-edit button[type=submit]")
                wait_for(lambda: api.item("olives")["store"] == "Lidl, Hofer, Zzshop", what="olives in three stores")
                wait_for(lambda: "Zzshop" in api.stores(), what="new store in the store set")
                fill_add(page, "milk @")
                expect(page.locator("#chips .chip[data-store=Zzshop]")).to_be_visible()
                fill_add(page, "")

            check("sheet: store picker filters, adds a new store to the set", sheet_store_new)

            def stores_editor():
                orig = api.stores()
                name = f"Zz{tag}"
                open_menu(page)
                page.click("[data-act=edit-stores]")
                expect(page.locator("#stores-form")).to_be_visible()
                page.wait_for_timeout(450)  # sheet slide-in
                before = page.locator("#stores-ul .store-li").count()
                assert before == len(orig) and before >= 2, (before, orig)
                first = orig[0]
                # duplicate (ignoring case) and empty adds are ignored
                page.fill("[data-store-add]", first.upper())
                page.keyboard.press("Enter")
                page.keyboard.press("Enter")
                assert page.locator("#stores-ul .store-li").count() == before
                page.fill("[data-store-add]", name)
                page.keyboard.press("Enter")
                expect(page.locator("#stores-ul .store-li")).to_have_count(before + 1)
                page.wait_for_timeout(100)
                # drag the new last row to the top by its grip
                g = page.locator("#stores-ul .store-li").last.locator(".grip").bounding_box()
                f = page.locator("#stores-ul .store-li").first.bounding_box()
                page.mouse.move(g["x"] + g["width"] / 2, g["y"] + g["height"] / 2)
                page.mouse.down()
                page.mouse.move(g["x"] + g["width"] / 2, f["y"] + 4, steps=8)
                page.mouse.up()
                expect(page.locator("#stores-ul .store-name").first).to_have_value(name)
                page.screenshot(path="web/tests/screenshots/stores-editor.png")
                # delete the old first store (now second), rename the new one
                page.locator("#stores-ul .store-li").nth(1).locator(".store-del").click()
                expect(page.locator("#stores-ul .store-li")).to_have_count(before)
                ren = f"{name}x"
                page.locator("#stores-ul .store-name").first.fill(ren)
                page.locator("#stores-ul .store-name").first.blur()
                page.click("#stores-form button[type=submit]")
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                expect(page.locator("#dlg-lists .store-names")).to_contain_text(ren)  # menu was kept, and shows the new set
                esc_all(page)
                try:
                    wait_for(lambda: api.stores()[0] == ren and first not in api.stores(), what="store set saved")
                    open_list(page, shop)
                    fill_add(page, "stores probe")
                    expect(page.locator(f"#chips .chip[data-store='{ren}']")).to_be_visible()
                    expect(page.locator(f"#chips .chip[data-store='{first}']")).to_have_count(0)
                    fill_add(page, "")
                    blur_all(page)
                finally:
                    api.set_stores(orig)
                    safe_reload(page)

            check("stores editor: add, dedupe, drag, delete, rename, save", stores_editor)

            def move_local():
                open_list(page, "Inbox")
                text = f"mover {tag}"
                add(page, text)
                synced(page, text)
                blur_all(page)
                move_item(page, text, shop)
                expect(row(page, text)).to_have_count(0)
                safe_reload(page)
                expect(page.locator("#list-name")).to_have_text("Inbox", timeout=10000)
                expect(row(page, text)).to_have_count(0)
                open_list(page, shop)
                expect(row(page, text)).to_be_visible()
                lid = next(i["list_id"] for i in api.items() if i["text"] == text)
                assert lid != next(i["list_id"] for i in api.items() if i["text"] == f"chip due {tag}")

            check("move item to another list via List row", move_local)

            def rows_tappable_after_switch():
                # Regression: after a move and a menu switch, taps once landed on #scroll.
                open_list(page, "Inbox")
                text = f"tap {tag}"
                add(page, text)
                blur_all(page)
                move_item(page, text, shop)
                open_list(page, shop)
                expect(page.locator("#toast")).to_be_hidden(timeout=6000)  # the Undo toast covers bottom rows
                page.wait_for_timeout(500)
                assert page.locator("#items .row").count() > 0
                bad = page.evaluate(HITJS)
                assert not bad, f"rows not hit-testable: {bad}"

            check("rows stay tappable after move + menu switch", rows_tappable_after_switch)

            if a.user2:
                api2 = Api(a.base, a.user2, a.password2)

                def share_two_users():
                    open_menu(page)
                    page.locator("#dlg-lists .menu-li[aria-current=true] .more-btn").click()
                    page.click("#dlg-sub [data-act=share]")
                    sel = page.locator("#dlg-share select")
                    expect(sel).to_be_visible()
                    sel.select_option(a.user2)
                    page.click("#dlg-share button[type=submit]")
                    expect(page.locator("#dlg-share .menu-btn")).to_have_count(2)
                    esc_all(page)
                    ctx2 = fast(p.chromium.launch(headless=not a.headed).new_context(viewport={"width": 390, "height": 844}))
                    pb = ctx2.new_page()
                    login(pb, base, a.user2, a.password2)
                    open_list(pb, shop)
                    expect(pb.locator("#list-sub .tag", has_text="Shared")).to_be_visible()
                    eggs = f"eggs {tag}"
                    add(page, eggs)
                    synced(page, eggs)
                    assert api2.item(eggs), "B cannot see A's item via API"
                    open_menu(pb)
                    pb.click("#sync-now")
                    pb.keyboard.press("Escape")
                    expect(pb.locator(".row .t", has_text=eggs)).to_be_visible(timeout=10000)
                    ctx2.close()

                check("two users: B sees A's item on shared list", share_two_users)

                def reminder_shared():
                    plan = f"Plan {tag}"
                    open_menu(page)
                    page.click("#dlg-lists [data-act=new-list]")
                    page.fill("#new-list input[name=name]", plan)
                    page.click("#new-list [data-kind=tasks]")
                    page.click("#new-list button[type=submit]")
                    expect(page.locator("#list-name")).to_have_text(plan)
                    open_menu(page)
                    page.locator("#dlg-lists .menu-li[aria-current=true] .more-btn").click()
                    page.click("#dlg-sub [data-act=share]")
                    page.locator("#dlg-share select").select_option(a.user2)
                    page.click("#dlg-share button[type=submit]")
                    expect(page.locator("#dlg-share .menu-btn")).to_have_count(2)
                    esc_all(page)
                    t = f"shared remind {tag}"
                    add(page, t)
                    synced(page, t)
                    row(page, t).locator("[data-act=edit]").click()
                    page.click("#dlg-edit [data-chip=remind]")
                    page.click("#dlg-edit [data-pick=tomorrow]")
                    page.click("#dlg-edit button[type=submit]")
                    expect(row(page, t).locator(".meta .remind")).to_have_text("Tomorrow 9:00")
                    assert wait_for(lambda: (api2.item(t) or {}).get("remind_at"), what="B sees remind_at via API")
                    ctx3 = fast(p.chromium.launch(headless=not a.headed).new_context(viewport={"width": 390, "height": 844}))
                    pc = ctx3.new_page()
                    login(pc, base, a.user2, a.password2)
                    open_list(pc, plan)
                    expect(row(pc, t).locator(".meta .remind")).to_have_text("Tomorrow 9:00", timeout=10000)
                    ctx3.close()

                check("two users: reminder on a shared task list is visible to B", reminder_shared)

                def logout_clears_all():
                    ctx4 = fast(p.chromium.launch(headless=not a.headed).new_context(viewport={"width": 1200, "height": 800}))
                    pl = ctx4.new_page()
                    login(pl, base, a.user2, a.password2)
                    pl.goto(root + "calendar/")  # the calendar imports the todo login into its own database
                    pl.wait_for_timeout(1500)
                    dump = """async () => {
                        const out = {};
                        for (const n of ['todo', 'calendar']) {
                            out[n] = await new Promise((res) => {
                                const r = indexedDB.open(n);
                                r.onerror = () => res(null);
                                r.onsuccess = () => {
                                    const db = r.result; const t = db.transaction([...db.objectStoreNames]);
                                    const c = {};
                                    for (const s of db.objectStoreNames) { const q = t.objectStore(s).count(); q.onsuccess = () => { c[s] = q.result; }; }
                                    t.oncomplete = () => { db.close(); res(c); };
                                };
                            });
                        }
                        return out;
                    }"""
                    pl.goto(base)
                    expect(pl.locator("#list-name")).not_to_have_text("Lists", timeout=10000)
                    before = pl.evaluate(dump)
                    assert before["calendar"].get("kv"), f"calendar has no token copy before logout: {before}"
                    pl.click("#settings-btn")
                    pl.click("#dlg-lists [data-act=settings]")
                    pl.click("[data-act=settings-logout]")
                    expect(pl.locator("#login")).to_be_visible()
                    after = pl.evaluate(dump)
                    for n, c in after.items():
                        assert not c or all(v == 0 for v in c.values()), f"{n} still holds data after logout: {after}"
                    ctx4.close()

                check("logout clears the data of todo and calendar", logout_clears_all)

                def move_shared():
                    plan = f"Plan {tag}"
                    text = f"moved in {tag}"
                    open_list(page, "Inbox")
                    add(page, text)
                    synced(page, text)
                    blur_all(page)
                    ctx4 = fast(p.chromium.launch(headless=not a.headed).new_context(viewport={"width": 390, "height": 844}))
                    pd = ctx4.new_page()
                    login(pd, base, a.user2, a.password2)
                    open_list(pd, plan)
                    expect(row(pd, text)).to_have_count(0)
                    move_item(page, text, plan)
                    assert wait_for(lambda: api2.item(text), what="B sees moved-in item via API")
                    open_menu(pd)
                    pd.click("#sync-now")
                    pd.keyboard.press("Escape")
                    expect(row(pd, text)).to_be_visible(timeout=10000)
                    # and back to the private Inbox: B loses it
                    open_list(page, plan)
                    move_item(page, text, "Inbox")
                    assert wait_for(lambda: not api2.item(text), what="item gone for B via API")
                    open_menu(pd)
                    pd.click("#sync-now")
                    pd.keyboard.press("Escape")
                    expect(row(pd, text)).to_have_count(0, timeout=10000)
                    history_settled(pd)  # the closing menu is still going back in history; a reload then aborts
                    pd.reload()
                    expect(row(pd, text)).to_have_count(0)
                    ctx4.close()

                check("two users: B gains a moved-in item and loses a moved-out one", move_shared)

            def checklist_reset():
                name = f"Pack {tag}"
                c1 = Api(a.base, a.user, a.password)
                lid = c1.c.post("/api/lists", json={"name": name, "kind": "tasks"}).json()["id"]
                open_menu(page)
                page.click("#sync-now")
                page.keyboard.press("Escape")
                open_list(page, name)
                open_menu(page)
                page.locator("#dlg-lists .menu-li", has=page.locator(".name", has_text=name)).first.locator(".more-btn").click()
                page.locator("#dlg-sub [data-pref=checklist] [data-v=true]").click()
                expect(page.locator("#dlg-sub [data-pref=checklist] [data-v=true]")).to_have_attribute("aria-pressed", "true")
                wait_for(lambda: next(x for x in c1.c.get("/api/lists").json() if x["id"] == lid)["checklist"],
                         what="checklist flag on server")
                esc_all(page)
                texts = [f"Socks {tag}", f"Passport {tag}", f"Charger {tag}"]
                for t in texts:
                    add(page, t)
                    synced(page, t)
                for t in texts[:2]:
                    row(page, t).locator("[data-act=tick]").click()
                    expect(row(page, t)).to_have_count(0, timeout=5000)
                wait_for(lambda: all(c1.item(t)["done"] for t in texts[:2]), what="two items done on server")
                expect(page.locator("[data-act=clear-done]")).to_have_count(0)
                if not page.locator(".done-foot").count():
                    page.click("[data-act=done-toggle]")
                page.screenshot(path="web/tests/screenshots/checklist-reset.png")
                page.locator(".done-foot [data-act=reset-list]").click()
                for t in texts[:2]:
                    expect(row(page, t)).to_be_visible()
                    expect(row(page, t)).not_to_have_class("row checked")
                expect(page.locator("#toast")).to_contain_text("Reset 2 items")
                wait_for(lambda: all(not c1.item(t)["done"] and c1.item(t)["done_at"] is None for t in texts),
                         what="items unticked on server")
                # all done -> prompt
                for t in texts:
                    row(page, t).locator("[data-act=tick]").click()
                expect(page.locator(".all-done")).to_contain_text("All done", timeout=5000)
                page.locator(".all-done [data-act=reset-list]").click()
                expect(row(page, texts[0])).to_be_visible()
                open_list(page, "Inbox")

            check("checklist list: Reset unticks done items and syncs", checklist_reset)

            def focus_on_open():
                safe_reload(page)
                # desktop: the field stays closed until q; the "+ Add item" row is shown instead
                expect(page.locator("#add-open")).to_be_visible()
                expect(page.locator("#add-input")).to_be_hidden()
                page.keyboard.press("q")
                expect(page.locator("#add-input")).to_be_focused()
                blur_all(page)

            check("app open: add field closed on desktop, q focuses it", focus_on_open)

            # ----- Today, Inbox and search -----
            def api_add(list_id, text, due=None, notes=None):
                body = {"id": str(uuid.uuid4()), "list_id": list_id, "text": text}
                if due:
                    body["due"] = due
                if notes:
                    body["notes"] = notes
                api.c.post("/api/items", json=body).raise_for_status()

            def today_view():
                from datetime import date, timedelta
                t = date.today()
                lists = api.c.get("/api/lists").json()
                inbox_id = api.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []}).json()["inbox_id"]
                other = api.c.post("/api/lists", json={"name": f"Work {tag}", "kind": "tasks"}).json()["id"]
                shop_id = next(l["id"] for l in lists if l["kind"] == "shopping")
                api_add(inbox_id, f"td-due {tag}", t.isoformat())
                api_add(other, f"td-late {tag}", (t - timedelta(days=3)).isoformat())
                api_add(other, f"td-none {tag}")
                api_add(other, f"td-soon {tag}", (t + timedelta(days=4)).isoformat())
                api_add(shop_id, f"td-shop {tag}", t.isoformat())
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    safe_reload(page)
                    expect(page.locator("#list-name")).not_to_have_text("Lists", timeout=10000)
                    page.locator("#side-lists .menu-btn", has=page.locator(".name", has_text="Today")).click()
                    expect(page.locator("#list-name")).to_have_text("Today")
                    expect(page.locator(".row .t", has_text=f"td-due {tag}")).to_be_visible(timeout=10000)
                    expect(page.locator(".row .t", has_text=f"td-late {tag}")).to_be_visible()
                    for gone in ("td-none", "td-soon", "td-shop"):
                        expect(page.locator(".row .t", has_text=f"{gone} {tag}")).to_have_count(0)
                    # overdue first, each row names its list
                    texts = page.locator("#items .row .t").all_inner_texts()
                    assert texts.index(f"td-late {tag}") < texts.index(f"td-due {tag}"), texts
                    expect(row(page, f"td-late {tag}").locator(".rlist")).to_have_text(f"Work {tag}")
                    # sidebar: Today and Inbox first, then a divider
                    names = page.locator("#side-lists > li").evaluate_all("els => els.slice(0, 3).map(e => e.className.includes('menu-div') ? '--' : e.querySelector('.name')?.textContent)")
                    assert names[:2] == ["Today", "Inbox"] or names[0] == "Today", names
                    # ticking works as in a normal list
                    row(page, f"td-late {tag}").locator("[data-act=tick]").click()
                    expect(page.locator(".row .t", has_text=f"td-late {tag}")).to_have_count(0)
                    wait_for(lambda: (api.item(f"td-late {tag}") or {}).get("done"), what="tick on server")
                    # adding in Today lands in the Inbox, dated today
                    open_add(page)
                    page.fill("#add-input", f"td-new {tag}")
                    page.press("#add-input", "Enter")
                    expect(page.locator(".row .t", has_text=f"td-new {tag}")).to_be_visible()
                    page.evaluate("document.getElementById('dlg-quick')?.close()")
                    it = wait_for(lambda: api.item(f"td-new {tag}"), what="new item on server")
                    assert it["list_id"] == inbox_id and (it["due"] or "")[:10] == t.isoformat(), it
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("today: due and overdue tasks of all lists, add goes to Inbox dated today", today_view)

            def menu_layers():
                inbox_row = lambda: page.locator("#dlg-lists .menu-li", has=page.locator(".name", has_text="Inbox")).first
                # Esc pops one layer: sub-view -> menu -> closed
                open_menu(page)
                page.locator("#dlg-lists").evaluate("e => { e.querySelector('.sheet-body').dataset.keep = '1'; }")
                inbox_row().locator(".more-btn").click()
                expect(page.locator("#dlg-sub")).to_be_visible()
                expect(page.locator("#dlg-lists")).to_be_visible()  # still open behind
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                expect(page.locator("#dlg-lists .menu-li").first).to_be_visible()
                assert page.evaluate("document.querySelector('#dlg-lists .sheet-body').dataset.keep") == "1", "menu was redrawn"
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                # Settings, same
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                expect(page.locator("#dlg-sub h2")).to_have_text("Settings")
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                expect(page.locator("#dlg-lists [data-act=settings]")).to_be_visible()
                page.keyboard.press("Escape")
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                # Back button and backdrop tap close only the top layer
                open_menu(page)
                page.click("#dlg-lists [data-act=trash]")
                expect(page.locator("#dlg-sub .trash")).to_be_visible()
                page.click("#dlg-sub .back")
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                expect(page.locator("#dlg-lists")).to_be_visible()
                inbox_row().locator(".more-btn").click()
                page.click("#dlg-sub .mg-back")
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                expect(page.locator("#dlg-lists")).to_be_visible()
                inbox_row().locator(".more-btn").click()
                page.mouse.click(5, 5)  # backdrop
                expect(page.locator("#dlg-sub")).not_to_be_visible()
                expect(page.locator("#dlg-lists")).to_be_visible()
                esc_all(page)
                expect(page.locator("#dlg-lists")).not_to_be_visible()

            check("menu: sub-views stack, Esc/back/backdrop pop one layer", menu_layers)

            def inbox_no_delete():
                open_menu(page)
                page.locator("#dlg-lists .menu-li", has=page.locator(".name", has_text="Inbox")).first.locator(".more-btn").click()
                expect(page.locator("#dlg-sub .mg-acts [data-act=share]")).to_be_visible()
                expect(page.locator("#dlg-sub .mg-acts .danger")).to_have_count(0)
                esc_all(page)
                open_menu(page)
                row = page.locator("#dlg-lists .menu-li", has=page.locator(".name", has_text="Today"))
                row.locator(".more-btn").click()
                expect(page.locator("#dlg-sub .mg h2")).to_have_text("Today")
                expect(page.locator("#dlg-sub .mg-acts")).to_have_count(0)
                page.locator("#dlg-sub .swatch[aria-pressed=false]").first.click()
                c = page.locator("#dlg-sub .swatch[aria-pressed=true]").get_attribute("data-c")
                esc_all(page)
                expect(page.locator("#dlg-lists")).not_to_be_visible()
                safe_reload(page)
                open_menu(page)
                expect(page.locator("#dlg-lists .menu-li[data-list=today]")).to_have_attribute("data-c", c)
                page.keyboard.press("Escape")

            check("inbox: no delete button; today has colour-only manage sheet", inbox_no_delete)

            def show_today_off():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=lists]")
                    page.locator("[data-screen-set=today_on] [data-v=false]").click()
                    esc_all(page)
                    expect(page.locator("#side-lists .menu-li", has=page.locator(".name", has_text="Today"))).to_have_count(0)
                    open_menu(page)
                    expect(page.locator("#dlg-lists .menu-li", has=page.locator(".name", has_text="Today"))).to_have_count(0)
                    page.keyboard.press("Escape")
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=lists]")
                    page.locator("[data-screen-set=today_on] [data-v=true]").click()
                    esc_all(page)
                    expect(page.locator("#side-lists .menu-li", has=page.locator(".name", has_text="Today"))).to_have_count(1)
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("settings: Show Today off hides it everywhere", show_today_off)

            def search_flow():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    inbox_id = api.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []}).json()["inbox_id"]
                    other = next(l["id"] for l in api.c.get("/api/lists").json() if l["name"] == f"Work {tag}")
                    api_add(other, f"Češnje {tag}", None, "sladke zelo")
                    api_add(inbox_id, f"kaj drugega {tag}")
                    safe_reload(page)
                    expect(page.locator("#list-name")).not_to_have_text("Lists", timeout=10000)
                    open_list(page, "Inbox")
                    page.keyboard.press("/")
                    expect(page.locator("#dlg-search")).to_be_visible()
                    expect(page.locator("#dlg-search .sr-in")).to_be_focused()
                    page.fill("#dlg-search .sr-in", f"cesnje {tag}")  # no accents typed
                    hit = page.locator("#dlg-search .sr-row", has_text=f"Češnje {tag}")
                    expect(hit).to_have_count(1, timeout=10000)
                    expect(hit.locator("mark").first).to_be_visible()
                    expect(hit).to_contain_text(f"Work {tag}")
                    page.fill("#dlg-search .sr-in", "sladke")  # notes are searched too
                    expect(page.locator("#dlg-search .sr-row", has_text=f"Češnje {tag}")).to_have_count(1)
                    page.fill("#dlg-search .sr-in", f"cesnje {tag}")
                    page.keyboard.press("Enter")
                    expect(page.locator("#dlg-search")).not_to_be_visible()
                    expect(page.locator("#list-name")).to_have_text(f"Work {tag}")
                    expect(page.locator("#dlg-edit .sh-text")).to_have_value(f"Češnje {tag}")
                    page.keyboard.press("Escape")
                    page.keyboard.press("Escape")
                    page.keyboard.press("/")
                    expect(page.locator("#dlg-search")).to_be_visible()
                    page.keyboard.press("Escape")
                    expect(page.locator("#dlg-search")).not_to_be_visible()
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("search: / finds items in other lists (accent-insensitive), Enter opens, Esc closes", search_flow)

            def trash_flow():
                name = f"tr-gone {tag}"
                add(page, name)
                synced(page, name)
                list_name = page.locator("#list-name").inner_text()
                row(page, name).locator(".t").click()
                page.click("#dlg-edit .sh-del")
                expect(page.locator(".row .t", has_text=name)).to_have_count(0)
                wait_for(lambda: api.item(name) is None, what="delete on server")
                open_menu(page)
                page.click("#dlg-lists [data-act=trash]")
                tr = page.locator("#dlg-sub .trash-row", has_text=name)
                expect(tr).to_have_count(1)
                expect(tr).to_contain_text(list_name)
                expect(tr).to_contain_text("just now")
                tr.locator("[data-act=restore]").click()
                expect(page.locator("#dlg-sub .trash-row", has_text=name)).to_have_count(0)
                esc_all(page)
                expect(page.locator(".row .t", has_text=name)).to_have_count(1)
                wait_for(lambda: api.item(name), what="restore on server")
                open_menu(page)
                page.click("#dlg-lists [data-act=trash]")
                expect(page.locator("#dlg-sub .trash-list .trash-row", has_text=name)).to_have_count(0)
                esc_all(page)

            check("trash: a deleted item shows in Trash and Restore brings it back", trash_flow)

            def update_app():
                # The file the server serves, which is not this repo's copy when the server runs with TODO_WEB_DIR.
                sw_file = Path(a.web_dir).expanduser() / "todo" / "sw.js"
                orig = sw_file.read_text()
                assert httpx.get(base + "sw.js").text == orig, f"the server does not serve {sw_file}; pass its web directory with --web-dir"
                try:
                    page.goto(base)
                    wait_for(lambda: page.evaluate("navigator.serviceWorker.controller !== null"), what="service worker controls the page")
                    page.evaluate("caches.open('zz-marker')")
                    page.evaluate("""() => {
                        sessionStorage.setItem('uplog', '[]');
                        new MutationObserver(() => {
                            const el = document.querySelector('#app-version');
                            if (!el) return;
                            const l = JSON.parse(sessionStorage.getItem('uplog'));
                            if (l[l.length - 1] !== el.textContent) { l.push(el.textContent); sessionStorage.setItem('uplog', JSON.stringify(l)); }
                        }).observe(document.body, { subtree: true, childList: true, characterData: true });
                    }""")
                    sw_file.write_text(orig.replace("const VERSION = '", "const VERSION = '9.9.9-test-", 1))
                    page.click("#settings-btn")
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=app]")
                    with page.expect_navigation(timeout=20000):
                        page.click("#dlg-sub [data-act=reload-app]")
                    log = page.evaluate("JSON.parse(sessionStorage.getItem('uplog'))")
                    assert any(re.fullmatch(r"Downloading \d+/\d+", t) for t in log), f"no progress shown: {log}"
                    assert "zz-marker" in page.evaluate("caches.keys()"), "caches were wiped"
                    expect(page.locator("#new-version")).to_have_count(0)  # the button started this change itself
                    page.click("#settings-btn")
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=app]")
                    expect(page.locator("#app-version")).to_have_text(re.compile(r"9\.9\.9-test-"), timeout=5000)
                finally:
                    sw_file.write_text(orig)

            check("Update app: progress, one reload, new version shown, caches kept", update_app)

            # ----- task states and Focus -----
            gtd = {"list": None}

            def gtd_item(text, **extra):
                body = {"id": str(uuid.uuid4()), "list_id": gtd["list"], "text": text, **extra}
                api.c.post("/api/items", json=body).raise_for_status()

            def gtd_focus():
                return [i["text"] for i in api.c.get("/api/focus").json()]

            def gtd_open(view):
                # Waiting and Someday are tabs of Next; "Next actions" and "Tasks" are now just Next
                tab = view.lower() if view in ("Waiting", "Someday") else None
                if tab or view in ("Next actions", "Tasks"):
                    view = "Next"
                page.locator("#side-lists .menu-btn", has=page.locator(".name", has_text=re.compile(f"^{view}$") if view in ("Next", "Today", "Inbox", "Focus", "Projects") else view)).first.click()
                expect(page.locator("#list-name")).to_have_text(view)
                if tab:
                    page.locator(f".ntab[data-ntab={tab}]").click()
                    expect(page.locator(f".ntab[data-ntab={tab}]")).to_have_attribute("aria-selected", "true")

            def gtd_reload():
                for n in range(3):  # a service-worker update can abort a reload
                    try:
                        safe_reload(page)
                        break
                    except Exception:  # noqa: BLE001
                        if n == 2:
                            raise
                        page.wait_for_timeout(1000)
                expect(page.locator("#list-name")).not_to_have_text("Lists", timeout=10000)

            def gtd_key(text, key):
                row(page, text).focus()
                page.keyboard.press(key)

            def gtd_shot(name):
                shots = os.environ.get("GTD_SHOTS")
                if not shots:
                    return
                os.makedirs(shots, exist_ok=True)
                page.emulate_media(color_scheme="dark")
                page.mouse.move(2, 2)
                page.wait_for_timeout(200)
                page.screenshot(path=str(Path(shots) / name))
                page.emulate_media(color_scheme="light")

            def gtd_setup():
                page.set_viewport_size({"width": 1280, "height": 800})
                gtd["list"] = api.c.post("/api/lists", json={"name": f"GTD {tag}", "kind": "tasks"}).json()["id"]
                for t in ("g-a1", "g-a2", "g-a3", "g-a4"):
                    gtd_item(f"{t} {tag}")
                gtd_item(f"g-due {tag}", due=datetime.date.today().isoformat())
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()
                gtd_reload()
                gtd_open(f"GTD {tag}")
                expect(row(page, f"g-a1 {tag}")).to_be_visible()

            def gtd_focus_key():
                gtd_setup()
                try:
                    gtd_key(f"g-a1 {tag}", "f")
                    expect(row(page, f"g-a1 {tag}").locator(".focusmark")).to_be_visible()
                    wait_for(lambda: f"g-a1 {tag}" in gtd_focus(), what="focus on server")
                    gtd_open("Focus")
                    expect(page.locator(".row .t", has_text=f"g-a1 {tag}")).to_have_count(1)
                    expect(page.locator(".row .t", has_text=f"g-a2 {tag}")).to_have_count(0)
                    expect(page.locator(".focus-group .ghead", has_text=f"GTD {tag}")).to_be_visible()
                    gtd_shot("gtd-focus-view.png")
                    gtd_open("Today")
                    texts = page.locator("#items .row .t").all_inner_texts()
                    assert texts.index(f"g-a1 {tag}") < texts.index(f"g-due {tag}"), texts  # Focus on top, then due today
                    assert f"g-a2 {tag}" not in texts, texts
                    gtd_open(f"GTD {tag}")
                    gtd_key(f"g-a1 {tag}", "f")  # off again
                    expect(row(page, f"g-a1 {tag}").locator(".focusmark")).to_have_count(0)
                    wait_for(lambda: f"g-a1 {tag}" not in gtd_focus(), what="focus off on server")
                    gtd_key(f"g-a1 {tag}", "f")
                    wait_for(lambda: f"g-a1 {tag}" in gtd_focus(), what="focus on again")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("gtd: f puts a task in Focus; Focus view groups by list, Today shows it on top", gtd_focus_key)

            def gtd_waiting_key():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    gtd_open(f"GTD {tag}")
                    page.evaluate("document.activeElement?.blur()")
                    gtd_key(f"g-a1 {tag}", "w")  # a focused task: Waiting takes it out of Focus
                    form = page.locator("[data-form=waiting]")
                    expect(form).to_be_visible()
                    form.locator("input[name=waiting-for]").fill("Ana")
                    form.locator("input[name=follow-up]").fill(datetime.date.today().isoformat())
                    form.locator("button[type=submit]").click()
                    expect(row(page, f"g-a1 {tag}").locator(".statelbl")).to_have_text("Waiting: Ana")
                    expect(row(page, f"g-a1 {tag}").locator(".focusmark")).to_have_count(0)
                    wait_for(lambda: (api.item(f"g-a1 {tag}") or {}).get("state") == "waiting", what="state on server")
                    it = api.item(f"g-a1 {tag}")
                    assert it["waiting_for"] == "Ana" and it["state_date"] == datetime.date.today().isoformat(), it
                    assert f"g-a1 {tag}" not in gtd_focus()
                    texts = page.locator("#items .row .t").all_inner_texts()  # Waiting sorts below Normal
                    assert texts.index(f"g-a1 {tag}") > texts.index(f"g-a4 {tag}"), texts
                    gtd_open("Today")  # follow-up date is today
                    expect(page.locator(".row .t", has_text=f"g-a1 {tag}")).to_have_count(1)
                    gtd_open("Waiting")
                    expect(page.locator(".row .t", has_text=f"g-a1 {tag}")).to_have_count(1)
                    gtd_open(f"GTD {tag}")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("gtd: w sets Waiting with a label, sorts below Normal, shows in Today and the Waiting view", gtd_waiting_key)

            def gtd_later_key():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    gtd_open(f"GTD {tag}")
                    gtd_key(f"g-a3 {tag}", "f")
                    wait_for(lambda: f"g-a3 {tag}" in gtd_focus(), what="a3 in focus")
                    gtd_key(f"g-a3 {tag}", "Shift+L")
                    panel = page.locator(".ctxm-panel")
                    expect(panel.first).to_be_visible()
                    names = [x.strip() for x in panel.first.locator(".ctxm-item").all_inner_texts()]
                    assert [n.split("\n")[0] for n in names][:4] == ["Tomorrow", "Next week (Monday)", "Pick date…", "Someday (no date)"], names
                    panel.first.locator(".ctxm-item", has_text="Tomorrow").click()
                    expect(row(page, f"g-a3 {tag}")).to_have_count(0)  # hidden behind the Later row
                    expect(page.locator(".later-head")).to_contain_text("Later (1)")
                    tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
                    wait_for(lambda: (api.item(f"g-a3 {tag}") or {}).get("state") == "later", what="later on server")
                    assert api.item(f"g-a3 {tag}")["state_date"] == tomorrow
                    assert f"g-a3 {tag}" not in gtd_focus()
                    page.locator("[data-act=later-toggle]").click()
                    expect(row(page, f"g-a3 {tag}")).to_be_visible()
                    expect(row(page, f"g-a3 {tag}").locator(".statelbl")).to_contain_text("Later")
                    page.locator("[data-act=later-toggle]").click()
                    expect(row(page, f"g-a3 {tag}")).to_have_count(0)
                    gtd_shot("gtd-list-waiting-later.png")  # Waiting task in the list, Later row collapsed
                    # Someday: no date
                    gtd_key(f"g-a4 {tag}", "Shift+L")
                    page.locator(".ctxm-panel .ctxm-item", has_text="Someday").click()
                    expect(page.locator(".later-head")).to_contain_text("Later (2)")
                    wait_for(lambda: (api.item(f"g-a4 {tag}") or {}).get("state") == "later", what="someday on server")
                    assert not api.item(f"g-a4 {tag}")["state_date"]
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("gtd: Shift+L sets Later; the Later row hides tasks and expands", gtd_later_key)

            def gtd_task_menu():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    gtd_open(f"GTD {tag}")
                    page.locator("[data-act=later-toggle]").click()
                    panel = page.locator(".ctxm-panel")
                    row(page, f"g-a1 {tag}").locator(".t").click(button="right")  # the Waiting task
                    expect(panel.first).to_be_visible()
                    names = [x.strip() for x in panel.first.locator(".ctxm-item").all_inner_texts()]
                    for want in ("Focus", "Waiting…", "Later", "Back to normal"):
                        assert any(n.startswith(want) for n in names), (want, names)
                    panel.first.locator(".ctxm-item", has_text="Later").hover()
                    expect(panel).to_have_count(2)
                    gtd_shot("gtd-task-menu.png")
                    panel.nth(1).locator(".ctxm-item", has_text="Someday").click()
                    expect(page.locator(".later-head")).to_contain_text("Later (3)")
                    # Back to normal from the menu
                    row(page, f"g-a1 {tag}").locator(".t").click(button="right")
                    panel.first.locator(".ctxm-item", has_text="Back to normal").click()
                    expect(row(page, f"g-a1 {tag}").locator(".statelbl")).to_have_count(0)
                    wait_for(lambda: (api.item(f"g-a1 {tag}") or {}).get("state") == "normal", what="normal on server")
                    # Focus from the menu
                    row(page, f"g-a1 {tag}").locator(".t").click(button="right")
                    panel.first.locator(".ctxm-item", has_text="Focus").first.click()
                    wait_for(lambda: f"g-a1 {tag}" in gtd_focus(), what="focus from menu")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("gtd: right-click menu has Focus, Waiting…, Later and Back to normal", gtd_task_menu)

            def gtd_editor_state():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    gtd_open(f"GTD {tag}")
                    row(page, f"g-a2 {tag}").locator(".t").click()
                    expect(page.locator("#dlg-edit")).to_be_visible()
                    page.locator("#dlg-edit [data-chip=state]").click()
                    page.locator("#dlg-edit [data-pick=waiting]").click()
                    page.locator("#dlg-edit input[name=waiting-for]").fill("Bor")
                    page.click("#dlg-edit [data-act=save]")
                    expect(row(page, f"g-a2 {tag}").locator(".statelbl")).to_have_text("Waiting: Bor")
                    wait_for(lambda: (api.item(f"g-a2 {tag}") or {}).get("waiting_for") == "Bor", what="editor state on server")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("gtd: the editor state chip sets Waiting", gtd_editor_state)

            def gtd_limit():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=focus]")
                    page.fill("#dlg-sub input[name=focus-limit]", "1")
                    page.click("#dlg-sub [data-form=focus-limit] button[type=submit]")
                    wait_for(lambda: api.c.get("/api/me").json()["focus_limit"] == 1, what="limit on server")
                    esc_all(page)
                    gtd_open(f"GTD {tag}")
                    # g-a1 is in Focus and the limit is 1: focusing a second task asks which one to drop
                    gtd_item(f"g-b1 {tag}")
                    gtd_reload()
                    gtd_open(f"GTD {tag}")
                    gtd_key(f"g-b1 {tag}", "f")
                    sheet = page.locator("#dlg-lists")
                    expect(sheet.locator("h2")).to_contain_text("Focus is full (1)")
                    assert f"g-b1 {tag}" not in gtd_focus()
                    sheet.locator("[data-act=focus-drop]", has_text=f"g-a1 {tag}").click()
                    wait_for(lambda: gtd_focus() == [f"g-b1 {tag}"], what="swapped focus on server")
                    expect(row(page, f"g-a1 {tag}").locator(".focusmark")).to_have_count(0)
                    expect(row(page, f"g-b1 {tag}").locator(".focusmark")).to_be_visible()
                    api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("gtd: over the Focus limit asks which task to drop (limit set in Settings)", gtd_limit)

            # ----- subtasks -----
            sub = {}

            def sub_add(text, parent=None, list_id=None, **extra):
                iid = str(uuid.uuid4())
                body = {"id": iid, "list_id": list_id or gtd["list"], "text": text, **extra}
                if parent:
                    body["parent_id"] = parent
                api.c.post("/api/items", json=body).raise_for_status()
                return iid

            def sub_srv(text):
                return next((i for i in api.c.get(f"/api/lists/{sub.get('lid') or gtd['list']}/items").json() if i["text"] == text), None)

            def sub_all(text):
                for l in api.c.get("/api/lists").json():
                    for i in api.c.get(f"/api/lists/{l['id']}/items").json():
                        if i["text"] == text:
                            return i
                return None

            def sub_key(text, key):
                """Focus the row (it is focusable once the list has been painted) and press a key."""
                for _ in range(10):
                    row(page, text).focus()
                    if page.evaluate("!!document.activeElement.closest('#items .row')"):
                        break
                    page.wait_for_timeout(100)
                page.keyboard.press(key)

            def sub_setup():
                page.set_viewport_size({"width": 1280, "height": 800})
                sub["p"] = sub_add(f"sp-proj {tag}")
                sub["k1"] = sub_add(f"sp-one {tag}", sub["p"])
                sub["k2"] = sub_add(f"sp-two {tag}", sub["p"])
                sub["k3"] = sub_add(f"sp-three {tag}", sub["p"])
                api.c.patch(f"/api/items/{sub['k1']}", json={"done": True}).raise_for_status()
                gtd_reload()
                gtd_open(f"GTD {tag}")
                expect(row(page, f"sp-proj {tag}")).to_be_visible()

            def sub_progress():
                sub_setup()
                pr = row(page, f"sp-proj {tag}")
                expect(pr.locator(".prog")).to_contain_text("1/3")
                expect(row(page, f"sp-two {tag}")).to_have_count(0)  # subtasks are never top-level rows
                pr.locator(".prog").click()
                expect(row(page, f"sp-two {tag}")).to_be_visible()
                expect(row(page, f"sp-one {tag}")).to_have_class(re.compile(r"\bsubrow\b"))
                texts = page.locator("#items .row .t").all_inner_texts()
                assert texts.index(f"sp-proj {tag}") < texts.index(f"sp-two {tag}") < texts.index(f"sp-three {tag}"), texts
                gtd_shot("gtd-subtasks-expanded.png")
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(300)
                gtd_shot("gtd-subtasks-expanded-phone.png")
                page.set_viewport_size({"width": 1280, "height": 800})
                gtd_reload()
                expect(row(page, f"sp-two {tag}")).to_be_visible()  # expanded state is remembered
                row(page, f"sp-proj {tag}").locator(".prog").click()
                expect(row(page, f"sp-two {tag}")).to_have_count(0)
                # keys: o opens, Left folds away from a subtask and lands on the project
                sub_key(f"sp-proj {tag}", "o")
                page.wait_for_timeout(300)
                expect(row(page, f"sp-two {tag}")).to_be_visible()
                sub_key(f"sp-two {tag}", "ArrowLeft")
                expect(row(page, f"sp-two {tag}")).to_have_count(0)
                page.keyboard.press("ArrowRight")
                page.wait_for_timeout(300)
                expect(row(page, f"sp-two {tag}")).to_be_visible()
                # j walks into the subtasks
                sub_key(f"sp-proj {tag}", "j")
                expect(page.locator("#items .row:focus .t")).to_have_text(f"sp-one {tag}")

            check("subtasks: progress row, expand and collapse, remembered, o / Left / Right, j walks in", sub_progress)

            def sub_inline_add():
                pr = row(page, f"sp-proj {tag}")
                expect(row(page, f"sp-two {tag}")).to_be_visible()
                page.locator(".row-add .addsub-btn").first.click()
                inp = page.locator(".row-add .addsub-in")
                expect(inp).to_be_focused()
                inp.fill(f"sp-four {tag}")
                page.keyboard.press("Enter")
                wait_for(lambda: (sub_srv(f"sp-four {tag}") or {}).get("parent_id") == sub["p"], what="inline subtask on server")
                expect(row(page, f"sp-four {tag}")).to_be_visible()
                expect(page.locator(".row-add .addsub-in")).to_be_focused()  # stays open for the next one
                page.keyboard.type(f"sp-five {tag}")
                page.keyboard.press("Enter")
                wait_for(lambda: (sub_srv(f"sp-five {tag}") or {}).get("parent_id") == sub["p"], what="second inline subtask")
                page.keyboard.press("Escape")
                expect(page.locator(".row-add .addsub-in")).to_have_count(0)
                expect(pr.locator(".prog")).to_contain_text("1/5")
                # Shift+A on a task adds a subtask under it
                sub_key(f"g-a2 {tag}", "A")
                page.keyboard.type(f"sp-key {tag}")
                page.keyboard.press("Enter")
                wait_for(lambda: (sub_srv(f"sp-key {tag}") or {}).get("parent_id") not in (None, sub["p"]), what="subtask via Shift+A")
                page.keyboard.press("Escape")

            check("subtasks: inline Add subtask row, Enter adds and stays, Shift+A", sub_inline_add)

            def sub_complete_prompt():
                pr = row(page, f"sp-proj {tag}")
                pr.locator("[data-act=tick]").click()
                sheet = page.locator("#dlg-lists")
                expect(sheet.locator("h2")).to_have_text("Also complete 4 open subtasks?")
                gtd_shot("gtd-complete-parent-prompt.png")
                sheet.locator("[data-act=complete-cancel]").click()
                page.wait_for_timeout(500)
                assert not sub_srv(f"sp-proj {tag}")["done"]
                pr.locator("[data-act=tick]").click()
                sheet.locator("[data-act=complete-only]").click()
                wait_for(lambda: sub_srv(f"sp-proj {tag}")["done"], what="project completed alone")
                assert not sub_srv(f"sp-two {tag}")["done"]
                # a subtask of a done project can be completed and un-completed; the project stays done
                api.c.patch(f"/api/items/{sub['k1']}", json={"done": False}).raise_for_status()
                assert sub_srv(f"sp-proj {tag}")["done"]
                api.c.patch(f"/api/items/{sub['p']}", json={"done": False}).raise_for_status()
                gtd_reload()
                pr = row(page, f"sp-proj {tag}")
                expect(pr).to_be_visible()
                pr.locator("[data-act=tick]").click()
                expect(sheet.locator("h2")).to_have_text("Also complete 5 open subtasks?")
                sheet.locator("[data-act=complete-all]").click()
                wait_for(lambda: sub_srv(f"sp-proj {tag}")["done"] and all(sub_srv(f"sp-{n} {tag}")["done"] for n in ("one", "two", "three", "four", "five")),
                         what="project and subtasks completed")
                api.c.patch(f"/api/items/{sub['p']}", json={"done": False}).raise_for_status()
                for n in ("one", "two", "three", "four", "five"):
                    api.c.patch(f"/api/items/{sub_srv(f'sp-{n} {tag}')['id']}", json={"done": False}).raise_for_status()
                gtd_reload()

            check("subtasks: completing a project asks 'Also complete N open subtasks?'", sub_complete_prompt)

            def sub_move_delete():
                other = api.c.post("/api/lists", json={"name": f"GTD2 {tag}", "kind": "tasks"}).json()["id"]
                sub["other"] = other
                gtd_reload()
                gtd_open(f"GTD {tag}")
                expect(row(page, f"sp-proj {tag}")).to_be_visible()
                sub_key(f"sp-proj {tag}", "m")
                page.locator("#sel-move-lists .menu-btn", has_text=f"GTD2 {tag}").click()
                wait_for(lambda: {i["text"] for i in api.c.get(f"/api/lists/{other}/items").json()} >= {f"sp-proj {tag}", f"sp-two {tag}", f"sp-five {tag}"},
                         what="project and subtasks moved on the server")
                moved = {i["text"]: i for i in api.c.get(f"/api/lists/{other}/items").json()}
                assert moved[f"sp-two {tag}"]["parent_id"] == sub["p"]
                expect(row(page, f"sp-two {tag}")).to_have_count(0)  # gone from this list, subtasks too
                gtd_open(f"GTD2 {tag}")
                expect(row(page, f"sp-proj {tag}").locator(".prog")).to_be_visible()
                # delete: one Undo brings the project and its subtasks back
                sub_key(f"sp-proj {tag}", "Delete")
                wait_for(lambda: not any(i["text"].startswith("sp-") for i in api.c.get(f"/api/lists/{other}/items").json()), what="project and subtasks deleted")
                expect(page.locator("#toast")).to_contain_text("subtasks")
                page.locator("#toast button").click()
                wait_for(lambda: len([i for i in api.c.get(f"/api/lists/{other}/items").json() if i["text"].startswith("sp-")]) == 6,
                         what="undo restores the project and its subtasks")
                sub["lid"] = other

            check("subtasks: moving a project moves its subtasks; delete and one Undo", sub_move_delete)

            def sub_menu_make():
                sub_add(f"sp-h1 {tag}", list_id=gtd["list"])
                sub_add(f"sp-h2 {tag}", list_id=gtd["list"])
                gtd_reload()
                gtd_open(f"GTD {tag}")
                sub["lid"] = gtd["list"]
                row(page, f"sp-h1 {tag}").click(button="right")
                panel = page.locator(".ctxm-panel")
                panel.first.locator(".ctxm-item", has_text="Add subtask").click()
                page.keyboard.type(f"sp-menu {tag}")
                page.keyboard.press("Enter")
                wait_for(lambda: (sub_srv(f"sp-menu {tag}") or {}).get("parent_id") not in (None,), what="Add subtask from the menu")
                page.keyboard.press("Escape")
                # Make subtask of... then Make top-level
                row(page, f"sp-h2 {tag}").click(button="right")
                page.locator(".ctxm-panel").first.locator(".ctxm-item", has_text="Make subtask of").click()
                page.locator("#parent-pick .menu-btn", has_text=f"g-a2 {tag}").click()
                wait_for(lambda: (sub_srv(f"sp-h2 {tag}") or {}).get("parent_id") == sub_srv(f"g-a2 {tag}")["id"], what="made a subtask")
                expect(row(page, f"sp-h2 {tag}")).to_have_class(re.compile(r"\bsubrow\b"))  # now under g-a2
                row(page, f"sp-h2 {tag}").click(button="right")
                page.locator(".ctxm-panel").first.locator(".ctxm-item", has_text="Make top-level").click()
                wait_for(lambda: (sub_srv(f"sp-h2 {tag}") or {}).get("parent_id") is None, what="made top-level again")

            check("subtasks: right-click Add subtask, Make subtask of..., Make top-level", sub_menu_make)

            def sub_editor():
                gtd_open(f"GTD {tag}")
                row(page, f"sp-h1 {tag}").locator("[data-act=edit]").click()
                dlg = page.locator("#dlg-edit")
                expect(dlg.locator(".sh-subs-h")).to_contain_text("Subtasks")
                dlg.locator("input.sub-add").fill(f"sp-ed {tag}")
                page.keyboard.press("Enter")
                wait_for(lambda: (sub_srv(f"sp-ed {tag}") or {}).get("parent_id") == sub_srv(f"sp-h1 {tag}")["id"], what="subtask from the editor")
                dlg.locator(".sub-item", has_text=f"sp-ed {tag}").locator("[data-act=sub-tick]").click()
                wait_for(lambda: sub_srv(f"sp-ed {tag}")["done"], what="subtask ticked in the editor")
                dlg.locator(".sub-item", has_text=f"sp-ed {tag}").locator("[data-act=sub-del]").click()
                wait_for(lambda: sub_srv(f"sp-ed {tag}") is None, what="subtask deleted in the editor")
                # the Focus chip
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()
                chip = dlg.locator("[data-chip=focus]")
                expect(chip).to_have_attribute("aria-pressed", "false")
                chip.click()
                wait_for(lambda: f"sp-h1 {tag}" in gtd_focus(), what="Focus chip puts the task in Focus")
                expect(chip).to_have_attribute("aria-pressed", "true")
                chip.click()
                wait_for(lambda: f"sp-h1 {tag}" not in gtd_focus(), what="Focus chip takes it out again")
                page.keyboard.press("Escape")

            check("subtasks: editor lists, adds, ticks, deletes subtasks; Focus chip toggles Focus", sub_editor)

            def sub_focus_next():
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()
                pid = sub_add(f"sp-fn {tag}")
                sub_add(f"sp-step1 {tag}", pid)
                sub_add(f"sp-step2 {tag}", pid)
                gtd_reload()
                gtd_open(f"GTD {tag}")
                sub_key(f"sp-fn {tag}", "f")
                wait_for(lambda: f"sp-fn {tag}" in gtd_focus(), what="project in Focus")
                gtd_open("Focus")
                r = row(page, f"sp-fn {tag}")
                expect(r.locator(".t")).to_contain_text(f"sp-fn {tag} → sp-step1 {tag}")
                gtd_shot("gtd-focus-next-step.png")
                r.locator("[data-act=tick]").click()  # completes the next step, not the project
                wait_for(lambda: sub_srv(f"sp-step1 {tag}")["done"], what="next step completed")
                assert not sub_srv(f"sp-fn {tag}")["done"]
                expect(row(page, f"sp-fn {tag}").locator(".t")).to_contain_text(f"→ sp-step2 {tag}")
                # Today: a subtask with its own due date shows as "Parent › subtask"
                api.c.patch(f"/api/items/{sub_srv(f'sp-step2 {tag}')['id']}", json={"due": datetime.date.today().isoformat()}).raise_for_status()
                api.c.patch(f"/api/items/{sub_srv(f'sp-fn {tag}')['id']}", json={"focus": False}).raise_for_status()
                gtd_reload()
                gtd_open("Today")
                expect(row(page, f"sp-step2 {tag}").locator(".t")).to_contain_text(f"sp-fn {tag} › sp-step2 {tag}")
                gtd_open(f"GTD {tag}")

            check("subtasks: Focus shows 'Project → next step'; its tick completes the step; Today shows 'Parent › subtask'", sub_focus_next)

            def sel_focus():
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()
                sub_add(f"sp-s1 {tag}", list_id=gtd["list"])
                sub_add(f"sp-s2 {tag}", list_id=gtd["list"])
                for t in (f"sp-s1 {tag}", f"sp-s2 {tag}"):
                    iid = sub_srv(t)["id"]
                    api.c.patch(f"/api/items/{iid}", json={"focus": False}).raise_for_status()
                gtd_reload()
                gtd_open(f"GTD {tag}")
                expect(page.locator("#settings-btn")).to_have_attribute("data-state", "ok")
                page.wait_for_timeout(500)  # the sync after the reload re-draws the rows and would clear a selection
                b = body_box(page, f"sp-s1 {tag}")
                page.mouse.move(b["x"] + 40, b["y"] + b["height"] / 2)
                page.mouse.down()
                page.wait_for_timeout(700)
                page.mouse.up()
                expect(page.locator("#selbar")).to_be_visible()
                row(page, f"sp-s2 {tag}").click()
                page.locator("#selbar [data-sel=focus]").click()
                wait_for(lambda: {f"sp-s1 {tag}", f"sp-s2 {tag}"} <= set(gtd_focus()), what="selection bar puts both in Focus")
                # all in Focus: the same button takes them out
                b = body_box(page, f"sp-s1 {tag}")
                page.mouse.move(b["x"] + 40, b["y"] + b["height"] / 2)
                page.mouse.down()
                page.wait_for_timeout(700)
                page.mouse.up()
                row(page, f"sp-s2 {tag}").click()
                expect(page.locator("#selbar [data-sel=focus] span")).to_have_text("Unfocus")
                page.locator("#selbar [data-sel=focus]").click()
                wait_for(lambda: not ({f"sp-s1 {tag}", f"sp-s2 {tag}"} & set(gtd_focus())), what="selection bar takes both out of Focus")

            check("gtd: selection bar Focus button puts selected tasks in or out of Focus", sel_focus)

            # ----- projects and next actions -----
            pj = {}

            def pj_srv(text):
                return next((i for i in api.c.get(f"/api/lists/{pj['lid']}/items").json() if i["text"] == text), None)

            def pj_setup():
                page.set_viewport_size({"width": 1280, "height": 800})
                pj["lid"] = api.c.post("/api/me/tasks").json()["id"]  # projects live in the private Tasks list (created on first use)
                pj["other"] = api.c.post("/api/lists", json={"name": f"PJ {tag}", "kind": "tasks"}).json()["id"]
                api.c.patch("/api/me", json={"focus_limit": 0}).raise_for_status()
                pj["p"] = sub_add(f"pj-main {tag}", list_id=pj["lid"])
                sub_add(f"pj-s1 {tag}", pj["p"], list_id=pj["lid"])
                sub_add(f"pj-s2 {tag}", pj["p"], list_id=pj["lid"])
                api.c.patch(f"/api/items/{pj['p']}", json={"goal": f"pj goal {tag}"}).raise_for_status()
                pj["stuck"] = sub_add(f"pj-stuck {tag}", list_id=pj["lid"], kind="project")
                pj["tasks"] = pj["lid"]
                sub_add(f"pj-single {tag}", list_id=pj["tasks"])
                sub_add(f"pj-elsewhere {tag}", list_id=pj["other"])  # a To do task in another list: not a next action
                gtd_reload()

            def pj_card(text):
                return page.locator(".pcard", has=page.locator(".ptitle", has_text=text))

            def pj_projects_screen():
                pj_setup()
                assert pj_srv(f"pj-main {tag}")["kind"] == "project"  # first subtask made it a project
                gtd_open("Projects")
                c = pj_card(f"pj-main {tag}")
                expect(c.locator(".pgoal")).to_have_text(f"pj goal {tag}")
                expect(c.locator(".pnext")).to_contain_text(f"pj-s1 {tag}")
                expect(c.locator(".pfoot")).to_contain_text("0/2 done")
                expect(c).not_to_have_class(re.compile(r"\bstuck\b"))
                expect(pj_card(f"pj-stuck {tag}")).to_have_class(re.compile(r"\bstuck\b"))  # no next action: red
                expect(pj_card(f"pj-stuck {tag}")).to_contain_text("No next action")
                c.locator("[data-act=project-focus]").click()
                wait_for(lambda: f"pj-main {tag}" in gtd_focus(), what="project in Focus")
                expect(c.locator("[data-act=project-focus]")).to_have_text("★ in Focus")
                c.locator(".ptitle").click()
                expect(page.locator("#list-name")).to_have_text(f"pj-main {tag}")
                expect(page.locator("#list-sub")).to_contain_text(f"pj goal {tag}")

            check("projects: cards with goal, next action, progress, Focus; a stuck project is red; a card opens", pj_projects_screen)

            def pj_project_screen():
                first = row(page, f"pj-s1 {tag}")
                expect(first).to_have_class(re.compile(r"\bisnext\b"))
                expect(row(page, f"pj-s2 {tag}")).not_to_have_class(re.compile(r"\bisnext\b"))
                inp = page.locator(".step-add .addsub-in")
                inp.click()
                inp.fill(f"pj-s3 {tag}")
                page.keyboard.press("Enter")
                wait_for(lambda: (pj_srv(f"pj-s3 {tag}") or {}).get("parent_id") == pj["p"], what="step added on server")
                expect(page.locator(".step-add .addsub-in")).to_be_focused()
                page.locator("[data-act=project-order][data-v='1']").click()
                wait_for(lambda: pj_srv(f"pj-main {tag}")["parallel"] is True, what="Any order on server")
                for t in ("pj-s1", "pj-s2", "pj-s3"):
                    expect(row(page, f"{t} {tag}")).to_have_class(re.compile(r"\bisnext\b"))
                row(page, f"pj-s1 {tag}").locator("[data-act=step-state][data-v=later]").click()
                wait_for(lambda: pj_srv(f"pj-s1 {tag}")["state"] == "later", what="step to Someday")
                expect(row(page, f"pj-s1 {tag}")).not_to_have_class(re.compile(r"\bisnext\b"))
                row(page, f"pj-s2 {tag}").locator("[data-act=tick]").click()
                wait_for(lambda: pj_srv(f"pj-s2 {tag}")["done"], what="step done")
                expect(page.locator("[data-group=steps-done] .row .t", has_text=f"pj-s2 {tag}")).to_be_visible()
                page.locator("[data-act=project-order][data-v='0']").click()
                wait_for(lambda: pj_srv(f"pj-main {tag}")["parallel"] is False, what="In order on server")
                page.locator("[data-act=back-projects]").click()
                expect(page.locator("#list-name")).to_have_text("Projects")

            check("projects: project screen marks next actions, adds a step, In order / Any order, Someday, done steps", pj_project_screen)

            def pj_next_actions():
                gtd_open("Next actions")
                proj = page.locator("[data-group=next-proj]")
                single = page.locator("[data-group=next-single]")
                expect(proj.locator(".row .t", has_text=f"pj-s3 {tag}")).to_have_count(1)
                expect(proj.locator(".row .t", has_text=f"pj-s3 {tag}")).to_contain_text(f"pj-main {tag} ›")
                expect(proj.locator(".row", has=page.locator(".t", has_text=f"pj-s3 {tag}")).locator(".focusmark")).to_be_visible()
                expect(page.locator(".row .t", has_text=f"pj-s1 {tag}")).to_have_count(0)  # Someday
                expect(page.locator(".row .t", has_text=f"pj-s2 {tag}")).to_have_count(0)  # done
                expect(single.locator(".row .t", has_text=f"pj-single {tag}")).to_have_count(1)
                expect(page.locator(".row .t", has_text=f"pj-elsewhere {tag}")).to_have_count(0)  # single tasks come from Tasks only
                expect(page.locator(".row .t", has_text=re.compile(f"^pj-main {tag}$"))).to_have_count(0)  # projects are not single tasks
                expect(page.locator(".row .t", has_text=re.compile(f"^pj-stuck {tag}$"))).to_have_count(0)
                # Any order: every To do step is a next action
                api.c.patch(f"/api/items/{pj['p']}", json={"parallel": True}).raise_for_status()
                api.c.patch(f"/api/items/{pj_srv(f'pj-s1 {tag}')['id']}", json={"state": "normal"}).raise_for_status()
                gtd_reload()
                gtd_open("Next actions")
                expect(page.locator("[data-group=next-proj] .row .t", has_text=f"pj-s1 {tag}")).to_have_count(1)
                expect(page.locator("[data-group=next-proj] .row .t", has_text=f"pj-s3 {tag}")).to_have_count(1)
                api.c.patch(f"/api/items/{pj['p']}", json={"focus": False}).raise_for_status()
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()

            check("next actions: project next actions and single To do tasks of Tasks, not Someday, done, projects or other lists", pj_next_actions)

            # ----- Inbox, Clarify and the lists wizard -----
            cl = {}

            def cl_srv(text):
                return next((i for i in api.items() if i["text"] == text), None)

            def cl_me():
                return api.c.get("/api/me").json()

            def cl_dlg():
                return page.locator("#dlg-clarify")

            def cl_open_inbox():
                gtd_open("Inbox")
                page.locator("[data-act=clarify]").click()
                expect(cl_dlg()).to_be_visible()

            def cl_wizard():
                page.set_viewport_size({"width": 1280, "height": 800})
                api.c.patch("/api/me", json={"lists_wizard_at": None, "focus_limit": 0, "review_enabled": False}).raise_for_status()
                me = cl_me()
                cl["inbox"], cl["tasks"] = me["inbox_id"], me["tasks_id"]
                # Only this check's items in the Inbox, so Clarify's queue is known.
                for i in api.items():
                    if i["list_id"] == cl["inbox"] and not i["deleted"] and not i["done"]:
                        api.c.delete(f"/api/items/{i['id']}")
                cl["proj"] = api.c.post("/api/lists", json={"name": f"WZ-proj {tag}", "kind": "tasks"}).json()["id"]
                sub_add(f"wz-p1 {tag}", list_id=cl["proj"])
                sub_add(f"wz-p2 {tag}", list_id=cl["proj"])
                cl["area"] = api.c.post("/api/lists", json={"name": f"WZ-area {tag}", "kind": "tasks"}).json()["id"]
                sub_add(f"wz-a1 {tag}", list_id=cl["area"])
                cl["some"] = api.c.post("/api/lists", json={"name": f"WZ-some {tag}", "kind": "tasks"}).json()["id"]
                sub_add(f"wz-m1 {tag}", list_id=cl["some"])
                sub_add(f"wz-m2 {tag}", list_id=cl["some"])
                cl["shared"] = api.c.post("/api/lists", json={"name": f"WZ-shared {tag}", "kind": "tasks"}).json()["id"]
                if a.user2:
                    api.c.post(f"/api/lists/{cl['shared']}/members", json={"username": a.user2}).raise_for_status()
                sub_add(f"wz-s1 {tag}", list_id=cl["shared"])
                for t in ("c-now", "c-skip", "c-task", "c-step", "c-newproj", "c-list", "c-ref", "c-trash"):
                    sub_add(f"{t} {tag}", list_id=cl["inbox"])
                gtd_reload()
                gtd_open("Inbox")
                expect(page.locator("[data-act=clarify]")).to_have_text("Clarify (8)")
                page.locator("[data-act=clarify]").click()
                dlg = cl_dlg()
                expect(dlg.locator("[data-act=wz-start]")).to_be_visible()  # the first Clarify starts with the wizard
                page.keyboard.press("Enter")
                seen = set()
                for _ in range(60):
                    if not dlg.locator("[data-wz]").count():
                        break
                    name = dlg.locator(".cl-item .cl-t").inner_text().strip()
                    assert name not in seen, f"wizard showed {name} twice"
                    seen.add(name)
                    if name == f"WZ-proj {tag}":
                        page.keyboard.press("1")
                    elif name == f"WZ-area {tag}":
                        page.keyboard.press("2")
                        expect(dlg.locator("[data-act=wz-confirm]")).to_be_disabled()  # an area is needed first
                        dlg.locator("[data-wzarea=work]").click()
                    elif name == f"WZ-some {tag}":
                        expect(dlg.locator(".cl-opt")).to_have_count(4)  # project, area, Someday, keep
                        page.keyboard.press("3")
                    else:
                        page.keyboard.press("4")
                    expect(dlg.locator(".cl-opt.sel")).to_have_count(1)
                    page.keyboard.press("Enter")
                    expect(dlg.locator(".cl-item .cl-t", has_text=name)).to_have_count(0)
                assert {f"WZ-proj {tag}", f"WZ-area {tag}", f"WZ-some {tag}", f"WZ-shared {tag}"} <= seen, seen
                assert "Inbox" not in seen and "Tasks" not in seen, seen
                expect(dlg.locator(".cl-h")).to_have_text("Clarify")  # then Clarify itself
                wait_for(lambda: cl_me()["lists_wizard_at"], what="wizard done on the server")
                p = wait_for(lambda: next((i for i in api.items() if i.get("name") == f"WZ-proj {tag}" and i["kind"] == "project" and not i["deleted"]), None), what="project from list")
                assert p["list_id"] == cl["tasks"]
                cl["project"] = p["id"]
                for t in ("wz-p1", "wz-p2"):
                    wait_for(lambda t=t: (cl_srv(f"{t} {tag}") or {}).get("parent_id") == p["id"], what=f"{t} is a step")
                wait_for(lambda: (cl_srv(f"wz-a1 {tag}") or {}).get("area") == "work", what="area set")
                assert cl_srv(f"wz-a1 {tag}")["list_id"] == cl["tasks"]
                lists = {l["id"]: l for l in api.c.get("/api/lists").json()}
                assert cl["proj"] not in lists and cl["area"] not in lists and cl["some"] not in lists  # emptied personal lists went to Trash
                for t in ("wz-m1", "wz-m2"):  # Someday: the items are Someday tasks in Tasks, without a date
                    m = cl_srv(f"{t} {tag}")
                    assert m["list_id"] == cl["tasks"] and m["state"] == "later" and not m.get("state_date"), m
                assert cl_srv(f"wz-s1 {tag}")["list_id"] == cl["shared"]  # kept
                page.keyboard.press("Escape")
                expect(dlg).not_to_be_visible()
                gtd_reload()  # remembered: the next Clarify goes straight in
                cl_open_inbox()
                expect(dlg.locator(".cl-h")).to_have_text("Clarify")
                expect(dlg.locator("[data-act=wz-start]")).to_have_count(0)
                page.keyboard.press("Escape")

            check("clarify: the first Clarify starts the lists wizard (project, area, keep shared); done is remembered", cl_wizard)

            def cl_flow():
                cl_open_inbox()
                dlg = cl_dlg()
                count = dlg.locator(".rv-count")
                card = dlg.locator(".cl-item .cl-t")
                expect(count).to_have_text("1 of 8")
                expect(card).to_have_text(f"c-now {tag}")
                page.keyboard.press("1")
                expect(dlg.locator(".cl-opt.sel[data-kind=now]")).to_be_visible()
                page.keyboard.press("Enter")
                wait_for(lambda: cl_srv(f"c-now {tag}")["done"], what="Do it now ticks it off")
                expect(count).to_have_text("2 of 8")
                expect(dlg.locator(".rv-prog i")).to_have_attribute("style", re.compile(r"width: 13%"))
                expect(card).to_have_text(f"c-skip {tag}")
                dlg.locator("[data-act=cl-skip]").click()  # to the end
                expect(card).to_have_text(f"c-task {tag}")
                expect(count).to_have_text("2 of 8")
                page.keyboard.press("2")
                dlg.locator("#cl-text").fill(f"c-task edited {tag}")
                dlg.locator("[data-state=focus]").click()
                dlg.locator("[data-area=work]").click()
                expect(dlg.locator("#cl-text")).to_have_value(f"c-task edited {tag}")  # kept across the redraw
                page.keyboard.press("Enter")
                t = wait_for(lambda: cl_srv(f"c-task edited {tag}"), what="task saved")
                assert (t["list_id"], t["area"], t["state"]) == (cl["tasks"], "work", "normal"), t
                wait_for(lambda: f"c-task edited {tag}" in gtd_focus(), what="task in Focus")
                expect(card).to_have_text(f"c-step {tag}")
                page.keyboard.press("3")
                dlg.locator(".cl-chips .chip", has_text=f"WZ-proj {tag}").click()
                dlg.locator("[data-first]").click()
                expect(dlg.locator("[data-first]")).to_have_attribute("aria-pressed", "true")
                page.keyboard.press("Enter")
                st = wait_for(lambda: (cl_srv(f"c-step {tag}") or {}).get("parent_id") == cl["project"] and cl_srv(f"c-step {tag}"), what="step saved")
                assert st["position"] < cl_srv(f"wz-p1 {tag}")["position"], "first in the project"
                expect(card).to_have_text(f"c-newproj {tag}")
                page.keyboard.press("4")
                dlg.locator("#cl-next").fill("")
                page.keyboard.press("Enter")
                expect(dlg.locator(".cl-err")).to_contain_text("next action")  # a project needs one
                dlg.locator("#cl-name").fill(f"NP {tag}")
                dlg.locator("#cl-goal").fill(f"np goal {tag}")
                dlg.locator("#cl-next").fill(f"np-first {tag}")
                dlg.locator("[data-area=personal]").click()
                dlg.locator("#cl-next").press("Enter")  # Enter in a field confirms too
                np = wait_for(lambda: (cl_srv(f"c-newproj {tag}") or {}).get("kind") == "project" and cl_srv(f"c-newproj {tag}"), what="new project")
                assert (np["name"], np["goal"], np["area"], np["list_id"]) == (f"NP {tag}", f"np goal {tag}", "personal", cl["tasks"]), np
                wait_for(lambda: (cl_srv(f"np-first {tag}") or {}).get("parent_id") == np["id"], what="its next action")
                expect(card).to_have_text(f"c-list {tag}")
                page.keyboard.press("5")
                dlg.locator(".cl-chips .chip", has_text=f"WZ-shared {tag}").click()
                page.keyboard.press("Enter")
                wait_for(lambda: cl_srv(f"c-list {tag}")["list_id"] == cl["shared"], what="put in the shared list")
                expect(card).to_have_text(f"c-ref {tag}")
                page.keyboard.press("6")
                page.keyboard.press("Enter")
                wait_for(lambda: cl_srv(f"c-ref {tag}")["kind"] == "reference", what="reference")
                assert cl_srv(f"c-ref {tag}")["list_id"] == cl["tasks"]
                dlg.locator("[data-act=cl-undo]").click()  # Undo puts it back and shows it again
                expect(card).to_have_text(f"c-ref {tag}")
                wait_for(lambda: cl_srv(f"c-ref {tag}")["list_id"] == cl["inbox"] and cl_srv(f"c-ref {tag}")["kind"] == "task", what="undone")
                page.keyboard.press("6")
                page.keyboard.press("Enter")
                wait_for(lambda: cl_srv(f"c-ref {tag}")["kind"] == "reference", what="reference again")
                expect(card).to_have_text(f"c-trash {tag}")
                page.keyboard.press("7")
                page.keyboard.press("Enter")
                wait_for(lambda: cl_srv(f"c-trash {tag}")["deleted"], what="trash")
                expect(card).to_have_text(f"c-skip {tag}")  # the skipped one comes last
                expect(count).to_have_text("8 of 8")
                page.keyboard.press("2")
                page.keyboard.press("Enter")
                expect(dlg).not_to_be_visible()
                wait_for(lambda: cl_srv(f"c-skip {tag}")["list_id"] == cl["tasks"], what="last one saved")
                expect(page.locator("#toast")).to_contain_text("Inbox zero")
                expect(page.locator("[data-act=clarify]")).to_have_count(0)

            check("clarify: keys 1 to 7, Enter, Skip, progress, Undo; each choice saves the right thing", cl_flow)

            def cl_screens():
                gtd_open("Reference")
                expect(page.locator("[data-group=reference] .row .t", has_text=f"c-ref {tag}")).to_have_count(1)
                gtd_open("Tasks")
                expect(page.locator(".row .t", has_text=f"c-ref {tag}")).to_have_count(0)  # a note, not a task
                gtd_open("Next actions")
                expect(page.locator("[data-group=next-single] .row .t", has_text=f"c-task edited {tag}")).to_have_count(1)
                expect(page.locator("[data-group=next-proj] .row .t", has_text=f"c-step {tag}")).to_have_count(1)
                expect(page.locator("[data-group=next-proj] .row .t", has_text=f"np-first {tag}")).to_have_count(1)
                expect(page.locator(".row .t", has_text=f"wz-s1 {tag}")).to_have_count(0)  # shared lists are not own work
                # The wizard again from Settings
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                page.click("#dlg-sub [data-page=lists]")
                page.click("#dlg-sub [data-act=lists-wizard]")
                expect(cl_dlg().locator("[data-act=wz-start]")).to_be_visible()
                cl_dlg().locator("[data-act=wz-later]").click()
                expect(cl_dlg()).not_to_be_visible()
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()

            check("clarify: Reference screen, Tasks hides notes, Next actions from Tasks and projects; wizard from Settings", cl_screens)

            # ----- project steps: drag to reorder; New project sheet; Clarify's new project -----
            def pj_steps_srv(pid):
                kids = [i for i in api.c.get(f"/api/lists/{pj['lid']}/items").json() if i.get("parent_id") == pid and not i["deleted"]]
                return [i["text"].split(" ")[0] for i in sorted(kids, key=lambda i: i["position"])]

            def pj_drag(src, dst, touch=False):
                """Drag the grip of step `src` onto step `dst` (mouse, or CDP touch events on a phone)."""
                a = row(page, f"{src} {tag}").locator(".sgrip").bounding_box()
                b = row(page, f"{dst} {tag}").bounding_box()
                x, y = a["x"] + a["width"] / 2, a["y"] + a["height"] / 2
                y2 = b["y"] + b["height"] / 2 + (8 if b["y"] > a["y"] else -8)
                if touch:
                    cdp = page.context.new_cdp_session(page)
                    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
                    for n in range(1, 9):
                        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y + (y2 - y) * n / 8}]})
                    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
                else:
                    page.mouse.move(x, y)
                    page.mouse.down()
                    page.mouse.move(x, (y + y2) / 2, steps=4)
                    page.mouse.move(x, y2, steps=4)
                    page.mouse.up()

            def pj_drag_steps():
                page.set_viewport_size({"width": 1280, "height": 800})
                pid = pj["ord"] = sub_add(f"pj-ord {tag}", list_id=pj["lid"], kind="project")
                for n in "abcd":
                    sub_add(f"pj-o{n} {tag}", pid, list_id=pj["lid"])
                gtd_reload()
                gtd_open("Projects")
                pj_card(f"pj-ord {tag}").locator(".ptitle").click()
                expect(page.locator("#list-name")).to_have_text(f"pj-ord {tag}")
                expect(page.locator(".steprow .sgrip")).to_have_count(4)
                expect(row(page, f"pj-oa {tag}")).to_have_class(re.compile(r"\bisnext\b"))
                pj_drag("pj-oc", "pj-oa")  # to the top: it becomes the next action
                wait_for(lambda: pj_steps_srv(pid) == ["pj-oc", "pj-oa", "pj-ob", "pj-od"], what="mouse drag saved on the server")
                expect(row(page, f"pj-oc {tag}")).to_have_class(re.compile(r"\bisnext\b"))
                expect(row(page, f"pj-oa {tag}")).not_to_have_class(re.compile(r"\bisnext\b"))
                assert [r.inner_text().split("\n")[0] for r in page.locator(".steprow .body .t").all()][:2] == [f"pj-oc {tag}", f"pj-oa {tag}"]
                pj_drag("pj-oc", "pj-od")  # to the end
                wait_for(lambda: pj_steps_srv(pid) == ["pj-oa", "pj-ob", "pj-od", "pj-oc"], what="drag to the end saved")
                expect(row(page, f"pj-oa {tag}")).to_have_class(re.compile(r"\bisnext\b"))
                gtd_reload()  # the order survives a reload
                gtd_open("Projects")
                pj_card(f"pj-ord {tag}").locator(".ptitle").click()
                expect(page.locator(".steprow .body .t").first).to_contain_text(f"pj-oa {tag}")
                # a click on a grip opens nothing and ticks nothing
                row(page, f"pj-ob {tag}").locator(".sgrip").click()
                expect(page.locator("#dlg-edit")).not_to_be_visible()
                assert pj_steps_srv(pid) == ["pj-oa", "pj-ob", "pj-od", "pj-oc"]

            check("projects: drag a step by its grip to reorder (mouse); the next action follows", pj_drag_steps)

            def pj_drag_phone():
                page.set_viewport_size({"width": 390, "height": 844})
                gtd_reload()
                pj_open_phone(f"pj-ord {tag}")
                pj_drag("pj-oa", "pj-ob", touch=True)
                wait_for(lambda: pj_steps_srv(pj["ord"]) == ["pj-ob", "pj-oa", "pj-od", "pj-oc"], what="touch drag saved")
                page.set_viewport_size({"width": 1280, "height": 800})

            def pj_open_phone(name):
                open_menu(page)
                page.locator("#dlg-lists .menu-btn", has=page.locator(".name", has_text="Projects")).first.click()
                pj_card(name).locator(".ptitle").click()
                expect(page.locator("#list-name")).to_have_text(name)

            check("projects: touch drag of a step on a phone", pj_drag_phone)

            def pj_new_sheet():
                page.set_viewport_size({"width": 1280, "height": 800})
                gtd_reload()
                gtd_open("Projects")
                page.locator("[data-act=project-new]").click()
                sheet = page.locator("#dlg-lists")
                expect(sheet.locator("h2")).to_have_text("New project")
                sheet.locator("[data-form=project-new] button[type=submit]").click()  # the name is required
                expect(sheet).to_be_visible()
                sheet.locator("[name=project-name]").fill(f"pj-new {tag}")
                sheet.locator("[name=project-goal]").fill(f"new goal {tag}")
                sheet.locator("[name=project-first]").fill(f"pj-new-first {tag}")
                sheet.locator("[data-parea=work]").click()
                sheet.locator("[data-form=project-new] button[type=submit]").click()
                expect(page.locator("#list-name")).to_have_text(f"pj-new {tag}")  # opens the new project
                np = wait_for(lambda: next((i for i in api.items() if i["text"] == f"pj-new {tag}" and not i["deleted"]), None), what="project on the server")
                assert (np["kind"], np["name"], np["goal"], np["area"], np["list_id"]) == ("project", f"pj-new {tag}", f"new goal {tag}", "work", cl["tasks"]), np
                first = wait_for(lambda: next((i for i in api.items() if i["text"] == f"pj-new-first {tag}"), None), what="first step")
                assert first["parent_id"] == np["id"]
                expect(row(page, f"pj-new-first {tag}")).to_have_class(re.compile(r"\bisnext\b"))
                # only a name: no goal, no step, no area
                gtd_open("Projects")
                page.locator("[data-act=project-new]").click()
                page.locator("#dlg-lists [name=project-name]").fill(f"pj-new2 {tag}")
                page.locator("#dlg-lists [name=project-name]").press("Enter")
                expect(page.locator("#list-name")).to_have_text(f"pj-new2 {tag}")
                np2 = wait_for(lambda: next((i for i in api.items() if i["text"] == f"pj-new2 {tag}" and not i["deleted"]), None), what="second project")
                assert (np2["kind"], np2["area"], np2["goal"]) == ("project", None, None), np2
                page.set_viewport_size({"width": 390, "height": 844})  # on a phone too
                open_menu(page)
                page.locator("#dlg-lists .menu-btn", has=page.locator(".name", has_text="Projects")).first.click()
                expect(page.locator("[data-act=project-new]")).to_be_visible()
                page.set_viewport_size({"width": 1280, "height": 800})

            check("projects: New project button on the Projects screen (name, goal, first step, area) creates and opens it", pj_new_sheet)

            def cl_new_project():
                page.set_viewport_size({"width": 1280, "height": 800})
                api.c.patch("/api/me", json={"focus_limit": 0}).raise_for_status()
                for i in api.items():
                    if i["list_id"] == cl["inbox"] and not i["deleted"] and not i["done"]:
                        api.c.delete(f"/api/items/{i['id']}")
                for t in ("c-np1", "c-np2"):
                    sub_add(f"{t} {tag}", list_id=cl["inbox"])
                gtd_reload()
                cl_open_inbox()
                dlg = cl_dlg()
                card = dlg.locator(".cl-item .cl-t")
                expect(card).to_have_text(f"c-np1 {tag}")
                page.keyboard.press("3")
                new = dlg.locator("[data-proj='__new']")
                expect(new).to_have_text("+ New project…")
                new.click()
                expect(dlg.locator("#cl-pname")).to_be_focused()
                page.keyboard.press("Enter")  # no name yet
                expect(dlg.locator(".cl-err")).to_contain_text("Name the new project")
                dlg.locator("#cl-pname").fill(f"CNP {tag}")
                dlg.locator("#cl-pgoal").fill(f"cnp goal {tag}")
                dlg.locator("[data-state=waiting]").click()
                dlg.locator("#cl-who").fill("Ana")
                expect(dlg.locator("#cl-pname")).to_have_value(f"CNP {tag}")  # kept across the redraw
                dlg.locator("#cl-pgoal").press("Enter")
                np = wait_for(lambda: next((i for i in api.items() if i["text"] == f"CNP {tag}" and not i["deleted"]), None), what="new project")
                assert (np["kind"], np["name"], np["goal"], np["list_id"]) == ("project", f"CNP {tag}", f"cnp goal {tag}", cl["tasks"]), np
                st = wait_for(lambda: (cl_srv(f"c-np1 {tag}") or {}).get("parent_id") == np["id"] and cl_srv(f"c-np1 {tag}"), what="item became its first step")
                assert (st["list_id"], st["state"], st["waiting_for"]) == (cl["tasks"], "waiting", "Ana"), st
                # second item: pick the project just made, then a Focus step into yet another new project (keyboard only)
                expect(card).to_have_text(f"c-np2 {tag}")
                page.keyboard.press("3")
                expect(dlg.locator(f"[data-proj='{np['id']}']")).to_be_visible()
                dlg.locator("[data-proj='__new']").click()
                dlg.locator("#cl-pname").fill(f"CNP2 {tag}")
                dlg.locator("[data-state=focus]").click()
                dlg.locator("#cl-pname").press("Enter")
                np2 = wait_for(lambda: next((i for i in api.items() if i["text"] == f"CNP2 {tag}" and not i["deleted"]), None), what="second new project")
                wait_for(lambda: (cl_srv(f"c-np2 {tag}") or {}).get("parent_id") == np2["id"], what="its step")
                wait_for(lambda: f"CNP2 {tag}" in gtd_focus(), what="project in Focus")
                expect(cl_dlg()).not_to_be_visible()
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()

            check("clarify: Part of a project, '+ New project…' makes the project and the item is its first step", cl_new_project)

            # ----- Navigation model: Next tabs, hidden Tasks list, swipe menu, Make it a project -----
            nm = {}

            def nm_srv(text):
                return next((i for i in api.items() if i["text"] == text and not i["deleted"]), None)

            def nm_tab(name):
                page.set_viewport_size({"width": 390, "height": 844})
                blur_all(page)
                page.locator(f"#tabs [data-tab={name}]").click()

            def nm_swipe(text, dx):
                bb = row(page, text).bounding_box()
                x, y = bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2
                page.mouse.move(x, y)
                page.mouse.down()
                page.mouse.move(x + dx / 2, y, steps=4)
                page.mouse.move(x + dx, y, steps=4)
                page.mouse.up()

            def next_tabs():
                nm["tasks"] = api.c.post("/api/me/tasks").json()["id"]
                nm["kept"] = api.c.post("/api/lists", json={"name": f"NM-kept {tag}", "kind": "tasks"}).json()["id"]
                sub_add(f"nm-todo {tag}", list_id=nm["tasks"])
                w = sub_add(f"nm-wait {tag}", list_id=nm["tasks"])
                api.c.patch(f"/api/items/{w}", json={"state": "waiting", "waiting_for": "Bob"}).raise_for_status()
                sm = sub_add(f"nm-some {tag}", list_id=nm["tasks"])
                api.c.patch(f"/api/items/{sm}", json={"state": "later"}).raise_for_status()
                safe_reload(page)
                nm_tab("next")
                expect(page.locator("#list-name")).to_have_text("Next")
                tabs = page.locator(".ntabs .ntab")
                expect(tabs).to_have_count(3)
                expect(tabs.nth(0)).to_contain_text("Next")
                expect(tabs.nth(1)).to_contain_text("Waiting")
                expect(tabs.nth(2)).to_contain_text("Someday")
                expect(tabs.nth(0)).to_have_attribute("aria-selected", "true")
                expect(page.locator(".row .t", has_text=f"nm-todo {tag}")).to_have_count(1)
                expect(page.locator(".row .t", has_text=f"nm-wait {tag}")).to_have_count(0)
                tabs.nth(1).click()
                expect(page.locator("#list-name")).to_have_text("Next")  # one screen, three tabs
                expect(tabs.nth(1)).to_have_attribute("aria-selected", "true")
                expect(page.locator(".row .t", has_text=f"nm-wait {tag}")).to_have_count(1)
                expect(page.locator(".row .t", has_text=f"nm-some {tag}")).to_have_count(0)
                tabs.nth(2).click()
                expect(page.locator(".row .t", has_text=f"nm-some {tag}")).to_have_count(1)
                expect(page.locator(".row .t", has_text=f"nm-todo {tag}")).to_have_count(0)
                expect(page.locator("#tabs [data-tab=next]")).to_have_class(re.compile(r"\bon\b"))
                # old deep links land on the tab
                for q, tab, text in (("?list=waiting", 1, "nm-wait"), ("#someday", 2, "nm-some"), ("?list=next", 0, "nm-todo")):
                    page.goto(a.base.rstrip("/") + "/" + q)
                    expect(page.locator("#list-name")).to_have_text("Next")
                    expect(page.locator(".ntabs .ntab").nth(tab)).to_have_attribute("aria-selected", "true")
                    expect(page.locator(".row .t", has_text=f"{text} {tag}")).to_have_count(1)
                page.goto(a.base)
                expect(page.locator("#list-name")).not_to_have_text("Lists")
                # the Tasks list is not a list anywhere
                open_menu(page)
                names = page.locator("#dlg-lists .menu-li .name").all_inner_texts()
                assert not {"Tasks", "Single task", "Waiting", "Someday"} & {n.strip() for n in names}, names
                esc_all(page)

            check("Next: Next, Waiting and Someday tabs; old links open the tab; no Tasks list in the menu", next_tabs)

            def tasks_hidden():
                t = f"nm-move {tag}"
                nm_tab("inbox")
                add(page, t)
                synced(page, t)
                row(page, t).locator(".t").click(button="right")
                page.locator(".ctxm-item", has_text="Move to…").first.click()
                sheet = page.locator("#dlg-lists")
                expect(sheet).to_be_visible()
                txt = sheet.inner_text()
                assert "Single task" in txt, txt
                assert not re.search(r"\bTasks\b", txt), txt
                page.keyboard.press("Escape")
                esc_all(page)

            check("Tasks list is called Single task in the move sheet and never Tasks", tasks_hidden)

            def swipe_quick_menu():
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)
                nm_tab("inbox")
                expect(page.locator("#list-name")).to_have_text("Inbox")
                t = f"nm-swipe {tag}"
                add(page, t)
                synced(page, t)
                nm_swipe(t, -160)
                menu = page.locator(".ctxm")
                for label in ("Someday", "Waiting for…", "Date…"):
                    expect(page.locator(".ctxm-item", has_text=label).first).to_be_visible()
                assert nm_srv(t)["state"] != "later"
                page.locator(".ctxm-item", has_text="Someday").first.click()
                wait_for(lambda: (nm_srv(t) or {}).get("state") == "later", what="swipe menu sets Someday")
                # right swipe ticks
                t2 = f"nm-swipe2 {tag}"
                add(page, t2)
                synced(page, t2)
                nm_swipe(t2, 160)
                wait_for(lambda: (nm_srv(t2) or {}).get("done"), what="right swipe ticks")
                # "Done and delete" mode: left swipe deletes
                page.evaluate("localStorage.setItem('todo-prefs', JSON.stringify({swipe: 'tick'}))")
                safe_reload(page)
                t3 = f"nm-swipe3 {tag}"
                add(page, t3)
                synced(page, t3)
                nm_swipe(t3, -160)
                expect(page.locator(".row .t", has_text=t3)).to_have_count(0)
                expect(page.locator(".ctxm-item")).to_have_count(0)
                page.evaluate("localStorage.removeItem('todo-prefs')")
                safe_reload(page)

            check("swipe: right ticks, left opens the quick menu (Someday, Waiting, Date); 'Done and delete' deletes", swipe_quick_menu)

            def make_project_ui():
                nm_tab("inbox")
                t = f"nm-proj {tag}"
                add(page, t)
                synced(page, t)
                row(page, t).locator(".t").click(button="right")
                expect(page.locator(".ctxm-item", has_text="Add subtask")).to_have_count(0)
                page.locator(".ctxm-item", has_text="Make it a project").first.click()
                wait_for(lambda: (nm_srv(t) or {}).get("kind") == "project", what="task became a project")
                expect(page.locator("#tabs [data-tab=projects]")).to_have_class(re.compile(r"\bon\b"))
                expect(page.locator("#list-name")).to_have_text(t)

            check("Make it a project: a plain Inbox task offers it instead of subtasks and opens the project", make_project_ui)

            def kept_subtasks_plain():
                t = f"nm-parent {tag}"
                par = sub_add(t, list_id=nm["kept"])
                sub_add(f"nm-child {tag}", par, list_id=nm["kept"])
                safe_reload(page)
                open_list(page, f"NM-kept {tag}")
                assert nm_srv(t)["kind"] != "project", nm_srv(t)
                row(page, t).locator(".t").click(button="right")
                expect(page.locator(".ctxm-item", has_text="Make it a project")).to_have_count(0)
                expect(page.locator(".ctxm-item", has_text="Add subtask").first).to_be_visible()
                page.keyboard.press("Escape")
                nm_tab("projects")
                expect(page.locator(".pcard .ptitle", has_text=t)).to_have_count(0)

            check("subtasks in a kept list stay plain subtasks; the parent is not a project", kept_subtasks_plain)

            def sidebar_model():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    side = page.locator("#side-lists .menu-li .name")
                    names = [n.strip() for n in side.all_inner_texts()]
                    assert names[:5] == ["Today", "Inbox", "Focus", "Next", "Projects"], names
                    expect(page.locator("#side-lists .plabel")).to_have_text("Lists")
                    assert f"NM-kept {tag}" in names, names
                    for gone in ("Waiting", "Someday", "Tasks", "Single task", "Next actions"):
                        assert gone not in names, names
                    expect(page.locator("#side .area-sw")).to_have_count(1)  # the Work/Personal/All switch stays
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("sidebar: Inbox, Today, Next, Projects, then Lists; no Waiting, Someday or Tasks; area switch stays", sidebar_model)

            # ----- Move to project -----
            mp = {}

            def mp_srv(text):
                return next((i for i in api.items() if i["text"] == text and not i["deleted"]), None)

            def mp_menu_existing():
                page.set_viewport_size({"width": 1280, "height": 800})
                t = cl["tasks"] = api.c.post("/api/me/tasks").json()["id"]
                mp["proj"] = sub_add(f"MP-proj {tag}", list_id=t, kind="project", name=f"MP-proj {tag}")
                sub_add(f"mp-first {tag}", mp["proj"], list_id=t)
                other = mp["other"] = api.c.post("/api/lists", json={"name": f"MP-other {tag}", "kind": "tasks"}).json()["id"]
                sub_add(f"mp-one {tag}", list_id=other, notes="keep me")
                api.c.patch(f"/api/items/{mp_srv(f'mp-one {tag}')['id']}", json={"state": "waiting", "waiting_for": "Ana"}).raise_for_status()
                sub_add(f"mp-has-kids {tag}", list_id=other)
                sub_add(f"mp-kid {tag}", mp_srv(f"mp-has-kids {tag}")["id"], list_id=other)
                gtd_reload()
                gtd_open(f"MP-other {tag}")
                for _ in range(4):  # a sync redraw can close the menu under the click
                    row(page, f"mp-one {tag}").locator(".t").click(button="right")
                    try:
                        page.locator(".ctxm-item", has_text="Move to project…").click(timeout=2000)
                        break
                    except Exception:  # noqa: BLE001
                        page.keyboard.press("Escape")
                expect(page.locator("#dlg-lists h2")).to_contain_text("to a project")
                expect(page.locator("#proj-pick [data-act=proj-new]")).to_have_text("+ New project…")
                page.locator(f"#proj-pick [data-proj='{mp['proj']}']").click()
                st = wait_for(lambda: mp_srv(f"mp-one {tag}")["parent_id"] == mp["proj"] and mp_srv(f"mp-one {tag}"), what="task became a step")
                first = mp_srv(f"mp-first {tag}")
                assert (st["list_id"], st["state"], st["waiting_for"], st["notes"]) == (cl["tasks"], "waiting", "Ana", "keep me"), st
                assert st["position"] > first["position"], (st["position"], first["position"])
                expect(page.locator("#toast")).to_contain_text("to \"MP-proj")
                page.locator("#toast button").click()
                st = wait_for(lambda: not mp_srv(f"mp-one {tag}")["parent_id"] and mp_srv(f"mp-one {tag}"), what="Undo restores the parent")
                assert st["list_id"] == other, st
                # keyboard: p opens the picker; a task with subtasks is refused
                sub_key(f"mp-has-kids {tag}", "p")
                expect(page.locator("#toast")).to_contain_text("Has steps of its own")
                sub_key(f"mp-one {tag}", "p")
                page.locator(f"#proj-pick [data-proj='{mp['proj']}']").click()
                wait_for(lambda: mp_srv(f"mp-one {tag}")["parent_id"] == mp["proj"], what="p key moved it")

            check("move to project: menu to an existing project keeps state and notes, goes last; Undo; key p; refuses a task with subtasks", mp_menu_existing)

            def mp_multi_new():
                page.set_viewport_size({"width": 1280, "height": 800})
                other = mp["other"]
                for n in ("a", "b"):
                    sub_add(f"mp-{n} {tag}", list_id=other)
                gtd_reload()
                gtd_open(f"MP-other {tag}")
                b = row(page, f"mp-a {tag}").locator(".body").bounding_box()
                page.mouse.move(b["x"] + 40, b["y"] + b["height"] / 2)
                page.mouse.down()
                page.wait_for_timeout(700)
                page.mouse.up()
                expect(page.locator("#selbar")).to_be_visible()
                row(page, f"mp-b {tag}").click()
                page.locator("#selbar [data-sel=project]").click()
                page.locator("#proj-pick [data-act=proj-new]").click()
                page.locator("[data-form=project-move-new] [name=project-name]").fill(f"MP-new {tag}")
                page.locator("[data-form=project-move-new] [name=project-goal]").fill("mp goal")
                page.locator("[data-form=project-move-new] button[type=submit]").click()
                np = wait_for(lambda: next((i for i in api.items() if i["text"] == f"MP-new {tag}" and not i["deleted"]), None), what="new project")
                assert (np["kind"], np["goal"], np["list_id"]) == ("project", "mp goal", cl["tasks"]), np
                wait_for(lambda: all(mp_srv(f"mp-{n} {tag}")["parent_id"] == np["id"] for n in "ab"), what="both are steps")
                assert mp_srv(f"mp-a {tag}")["list_id"] == cl["tasks"]
                page.locator("#toast button").click()
                wait_for(lambda: all(not mp_srv(f"mp-{n} {tag}")["parent_id"] and mp_srv(f"mp-{n} {tag}")["list_id"] == other for n in "ab"), what="Undo restores both")
                wait_for(lambda: not any(i["text"] == f"MP-new {tag}" and not i["deleted"] for i in api.items()), what="Undo removes the project made here")

            check("move to project: multi-select into a new project; Undo removes it again", mp_multi_new)

            def mp_out_and_edit_sheet():
                page.set_viewport_size({"width": 1280, "height": 800})
                gtd_reload()
                gtd_open("Tasks")
                if not page.locator("#items .row .t", has_text=f"mp-first {tag}").count():
                    row(page, f"MP-proj {tag}").locator(".prog").click()  # open the project in place
                for _ in range(4):  # a sync redraw can close the menu under the click
                    page.locator("#items .row .t", has_text=f"mp-first {tag}").first.click(button="right")
                    try:
                        page.locator(".ctxm-item", has_text="Move to project…").click(timeout=2000)
                        break
                    except Exception:  # noqa: BLE001
                        page.keyboard.press("Escape")
                page.locator("#proj-pick [data-act=proj-none]").click()
                wait_for(lambda: not mp_srv(f"mp-first {tag}")["parent_id"], what="step taken out of its project")
                page.locator("#toast button").click()
                wait_for(lambda: mp_srv(f"mp-first {tag}")["parent_id"] == mp["proj"], what="Undo puts the step back")
                # edit sheet chip
                gtd_open(f"MP-other {tag}")
                row(page, f"mp-a {tag}").locator("[data-act=edit]").click()
                page.locator("#dlg-edit [data-chip=project]").click()
                page.locator(f"#proj-pick [data-proj='{mp['proj']}']").click()
                wait_for(lambda: mp_srv(f"mp-a {tag}")["parent_id"] == mp["proj"], what="edit sheet chip moved it")

            check("move to project: a step goes out of its project (Undo); the edit sheet chip moves a task", mp_out_and_edit_sheet)

            # ----- Areas -----
            ar = {}

            def ar_srv(text):
                return next((i for i in api.items() if i["text"] == text and not i["deleted"]), None)

            def ar_rows(text):
                return page.locator("#items .row .t", has_text=text)

            def ar_scope(k):
                page.click(f"#side-areas [data-scope='{k}']")
                expect(page.locator(f"#side-areas [data-scope='{k}']")).to_have_attribute("aria-pressed", "true")

            def ar_switch():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    api.c.patch("/api/me", json={"areas": None, "lists_wizard_at": 1}).raise_for_status()
                    me = api.c.get("/api/me").json()
                    t = ar["tasks"] = api.c.post("/api/me/tasks").json()["id"]
                    for k, area in (("work", "work"), ("home", "personal"), ("none", None)):
                        sub_add(f"ar-{k} {tag}", list_id=t, **({"area": area} if area else {}))
                    ar["proj"] = sub_add(f"ar-proj {tag}", list_id=t, kind="project", name=f"ar-proj {tag}", area="work")
                    sub_add(f"ar-step {tag}", ar["proj"], list_id=t)  # a step follows its project's area
                    sub_add(f"ar-inbox {tag}", list_id=me["inbox_id"])
                    other = api.c.post("/api/lists", json={"name": f"AR-list {tag}", "kind": "tasks"}).json()["id"]
                    sub_add(f"ar-other {tag}", list_id=other)
                    gtd_reload()
                    expect(page.locator("#side-areas .asw-b")).to_have_text(["All", "Work", "Personal"])
                    ar_scope("")
                    gtd_open("Next actions")
                    for x in ("work", "home", "none", "step"):
                        expect(ar_rows(f"ar-{x} {tag}")).to_have_count(1)
                    expect(page.locator("#list-sub .area-tag")).to_have_count(0)
                    ar_scope("work")
                    expect(page.locator("#list-sub .area-tag")).to_have_text("Work")
                    expect(ar_rows(f"ar-work {tag}")).to_have_count(1)
                    expect(ar_rows(f"ar-step {tag}")).to_have_count(1)
                    expect(ar_rows(f"ar-home {tag}")).to_have_count(0)
                    expect(ar_rows(f"ar-none {tag}")).to_have_count(0)  # no area: under All only
                    gtd_open("Projects")
                    expect(page.locator(".pcard .ptitle", has_text=f"ar-proj {tag}")).to_have_count(1)
                    expect(page.locator(".pcard", has=page.locator(".ptitle", has_text=f"ar-proj {tag}")).locator(".apill")).to_have_text("Work")
                    gtd_open("Tasks")
                    expect(ar_rows(f"ar-work {tag}")).to_have_count(1)
                    expect(ar_rows(f"ar-home {tag}")).to_have_count(0)
                    expect(ar_rows(f"ar-none {tag}")).to_have_count(0)
                    gtd_open("Inbox")  # the Inbox and other lists are never filtered
                    expect(ar_rows(f"ar-inbox {tag}")).to_have_count(1)
                    expect(page.locator("#list-sub .area-tag")).to_have_count(0)
                    gtd_open(f"AR-list {tag}")
                    expect(ar_rows(f"ar-other {tag}")).to_have_count(1)
                    ar_scope("personal")
                    gtd_open("Projects")
                    expect(page.locator(".pcard .ptitle", has_text=f"ar-proj {tag}")).to_have_count(0)
                    gtd_open("Tasks")
                    expect(ar_rows(f"ar-home {tag}")).to_have_count(1)
                    expect(ar_rows(f"ar-work {tag}")).to_have_count(0)
                    gtd_open("Inbox")
                    add(page, f"ar-new {tag}")  # a new task joins the picked area (adding on Next goes to the Inbox)
                    wait_for(lambda: (ar_srv(f"ar-new {tag}") or {}).get("area") == "personal", what="new task in Personal")
                    gtd_reload()  # the pick is remembered on this device
                    expect(page.locator("#side-areas [data-scope=personal]")).to_have_attribute("aria-pressed", "true")
                    gtd_open("Next")
                    expect(ar_rows(f"ar-work {tag}")).to_have_count(0)
                    ar_scope("")
                    expect(ar_rows(f"ar-work {tag}")).to_have_count(1)
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("areas: the switch filters Next actions, Projects and Tasks, not the Inbox or other lists; new tasks join it; remembered", ar_switch)

            def ar_editor():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    gtd_open("Tasks")
                    row(page, f"ar-none {tag}").locator("[data-act=edit]").click()
                    sheet = page.locator("#dlg-edit")
                    expect(sheet).to_be_visible()
                    sheet.locator("[data-chip=area]").click()
                    sheet.locator("[data-pick='area:work']").click()
                    expect(sheet.locator("[data-chip=area] .sc-label")).to_have_text("Work")
                    sheet.locator("[data-act=save]").click()
                    wait_for(lambda: ar_srv(f"ar-none {tag}")["area"] == "work", what="area set in the editor")
                    gtd_open("Projects")
                    page.locator(".pcard .ptitle", has_text=f"ar-proj {tag}").click()
                    expect(page.locator("#list-name")).to_have_text(f"ar-proj {tag}")
                    page.click("[data-act=project-area][data-v=personal]")
                    wait_for(lambda: ar_srv(f"ar-proj {tag}")["area"] == "personal", what="area set on the project screen")
                    expect(page.locator("[data-act=project-area][data-v=personal]")).to_have_attribute("aria-pressed", "true")
                    ar_scope("work")  # the open project is not in Work: back to Projects
                    expect(page.locator("#list-name")).to_have_text("Projects")
                    ar_scope("")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("areas: the editor and the project screen set the area", ar_editor)

            def ar_settings():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    expect(page.locator("#dlg-sub [data-sum=areas]")).to_have_text("Work · Personal")
                    page.click("#dlg-sub [data-page=areas]")
                    form = page.locator("#dlg-sub [data-form=areas]")
                    form.locator(".area-row[data-key=work] input").fill("Lab")
                    form.locator(".area-row[data-key=personal] [data-act=area-remove]").click()
                    form.locator("input[name=area-new]").fill("Home")
                    form.locator("input[name=area-new]").press("Enter")
                    expect(form.locator("input[name=area-name]")).to_have_count(2)
                    # every change is saved at once, there is no Save button
                    wait_for(lambda: api.c.get("/api/me").json()["areas"] == [{"key": "work", "name": "Lab"}, {"key": "home", "name": "Home"}], what="areas saved")
                    expect(form.locator("[data-msg=areas]")).to_contain_text("Saved: Lab, Home")
                    esc_all(page)
                    expect(page.locator("#side-areas .asw-b")).to_have_text(["All", "Lab", "Home"])
                    gtd_open("Tasks")
                    ar_scope("home")  # ar-home has the removed area "personal": under All only
                    expect(ar_rows(f"ar-home {tag}")).to_have_count(0)
                    ar_scope("")
                    expect(ar_rows(f"ar-home {tag}")).to_have_count(1)
                    api.c.patch("/api/me", json={"areas": None}).raise_for_status()
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("areas: Settings renames, adds and removes areas; a removed area's items show under All only", ar_settings)

            # ----- weekly review in five steps -----
            rv = {}
            DAY_MS = 86400 * 1000

            def rv_now():
                return int(time.time() * 1000)

            def rv_item(text, age_days=0, list_id=None, **extra):
                """Create a task as if it was last touched `age_days` ago."""
                body = {"id": str(uuid.uuid4()), "list_id": list_id or gtd["list"], "text": text, "ts": rv_now() - int(age_days * DAY_MS), **extra}
                api.c.post("/api/items", json=body).raise_for_status()
                return body["id"]

            def rv_srv(text):
                return next((i for i in api.items() if i["text"] == text and not i["deleted"]), None)

            def rv_me():
                return api.c.get("/api/me").json()

            def rv_dlg():
                return page.locator("#dlg-review")

            def rv_shot(name):
                shots = os.environ.get("GTD3_SHOTS")
                if not shots:
                    return
                os.makedirs(shots, exist_ok=True)
                page.mouse.move(2, 2)
                page.wait_for_timeout(300)
                page.screenshot(path=str(Path(shots) / name))

            def rv_due_settings(**extra):
                """Review on, with a slot that passed yesterday at 00:00 (the browser's local day), not yet reviewed."""
                day = (page.evaluate("new Date().getDay()") + 6) % 7
                api.c.patch("/api/me", json={"review_enabled": True, "review_day": day, "review_time": "00:00",
                                             "last_review_at": rv_now() - 5 * DAY_MS, "review_snoozed_until": None, **extra}).raise_for_status()
                page.evaluate("localStorage.removeItem('todo-review-opened')")

            def rv_step(name):
                expect(rv_dlg().locator(f".rv-steps li[data-step={name}]")).to_have_class("on")

            def rv_row(text):
                return rv_dlg().locator(".rv-row-i", has=page.locator(".rv-row-t b", has_text=text))

            def rv_to_project(name):
                """Looks good (Enter) on project cards until the card of `name` shows."""
                title = rv_dlg().locator(".rv-proj .rv-title")
                for _ in range(80):
                    if title.count() and name in title.inner_text():
                        return
                    rv_dlg().locator("[data-act=rv-keep]").click()
                    page.wait_for_timeout(60)
                raise AssertionError(f"project card {name!r} never showed")

            def rv_auto_open():
                page.set_viewport_size({"width": 1280, "height": 800})
                gtd["list"] = gtd["list"] or api.c.post("/api/lists", json={"name": f"GTD {tag}", "kind": "tasks"}).json()["id"]
                me = rv_me()
                t = rv["tasks"] = api.c.post("/api/me/tasks").json()["id"]
                rv_item(f"rv-in1 {tag}", list_id=me["inbox_id"])
                rv["stuck"] = rv_item(f"rv-stuck {tag}", list_id=t, kind="project", name=f"rv-stuck {tag}", goal="Ship it")
                sub_add(f"rv-stuck-w {tag}", rv["stuck"], list_id=t, state="waiting", waiting_for="Bor")
                rv["proj"] = rv_item(f"rv-proj {tag}", list_id=t, kind="project", name=f"rv-proj {tag}", goal="The report is sent", area="work")
                sub_add(f"rv-pstep {tag}", rv["proj"], list_id=t)
                sub_add(f"rv-pstep2 {tag}", rv["proj"], list_id=t)
                rv["dproj"] = rv_item(f"rv-dproj {tag}", list_id=t, kind="project", name=f"rv-dproj {tag}")
                sub_add(f"rv-dstep {tag}", rv["dproj"], list_id=t)
                yday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
                rv_item(f"rv-wait {tag}", list_id=t, state="waiting", waiting_for="Ana", state_date=yday)
                rv_item(f"rv-wait2 {tag}", list_id=t, state="waiting", waiting_for="Ana", state_date=yday)
                rv_item(f"rv-some {tag}", list_id=t, state="later")
                rv["sproj"] = rv_item(f"rv-sproj {tag}", list_id=t, kind="project", name=f"rv-sproj {tag}", state="later")
                sub_add(f"rv-sstep {tag}", rv["sproj"], list_id=t)
                rv_item(f"rv-single {tag}", list_id=t)
                rv["limit"] = len(gtd_focus()) + 2  # room for two more stars in step 5
                api.c.patch("/api/me", json={"focus_limit": rv["limit"], "lists_wizard_at": 1}).raise_for_status()
                rv_due_settings()
                gtd_reload()
                dlg = rv_dlg()
                expect(dlg).to_be_visible(timeout=10000)  # opened by itself after the first sync
                expect(dlg.locator(".rv-steps li")).to_have_text(["1. Inbox", "2. Projects", "3. Waiting", "4. Someday", "5. Focus"])
                rv_step("inbox")
                expect(dlg.locator(".rv-count")).to_have_text("Step 1 of 5")
                page.keyboard.press("Escape")  # dismiss
                expect(dlg).not_to_be_visible()
                badge = page.locator("#review-badge")
                expect(badge).to_be_visible()
                yname = page.evaluate("new Date(Date.now() - 864e5).toLocaleDateString('en', { weekday: 'short' })")
                expect(badge).to_have_text(f"Review due since {yname}")
                gtd_reload()  # once per slot per device: no second automatic opening
                expect(page.locator("#review-badge")).to_be_visible()
                page.wait_for_timeout(1500)
                expect(dlg).not_to_be_visible()
                page.locator("#review-badge").click()
                expect(dlg).to_be_visible()
                rv_step("inbox")

            check("review: opens by itself when due, five steps; dismiss leaves the badge; the badge opens it again", rv_auto_open)

            def rv_inbox():
                dlg = rv_dlg()
                rv_step("inbox")
                expect(dlg.locator(".rv-inbox .rv-title")).to_contain_text("in the Inbox")
                rv_shot("review-inbox-desktop.png")
                n0 = int(dlg.locator(".rv-inbox .rv-title").inner_text().split()[0])
                page.keyboard.press("Enter")  # Clarify now
                cl = page.locator("#dlg-clarify")
                expect(cl).to_be_visible()
                page.keyboard.press("7")  # Trash
                page.keyboard.press("Enter")
                if n0 > 1:  # closing Clarify early comes back to step 1, with what is left
                    page.keyboard.press("Escape")
                    expect(cl).not_to_be_visible()
                    rv_step("inbox")
                    expect(dlg.locator(".rv-inbox .rv-title")).to_contain_text(f"{n0 - 1} item")
                    dlg.locator("[data-act=rv-clarify]").click()
                    expect(cl).to_be_visible()
                    for _ in range(n0 + 5):
                        if not cl.is_visible():
                            break
                        page.keyboard.press("7")
                        page.keyboard.press("Enter")
                        page.wait_for_timeout(150)
                expect(cl).not_to_be_visible()
                rv_step("projects")  # Inbox zero: on to the projects
                expect(page.locator("#toast")).to_contain_text("Inbox zero")
                wait_for(lambda: rv_srv(f"rv-in1 {tag}") is None, what="the inbox item trashed")

            check("review: step 1 Inbox: Clarify from the review comes back to it, then on to Projects", rv_inbox)

            def rv_projects():
                dlg = rv_dlg()
                rv_step("projects")
                rv_to_project(f"rv-stuck {tag}")
                card = dlg.locator(".rv-proj")
                expect(card).to_have_class(re.compile(r"\bstuck\b"))
                expect(card.locator(".rv-goal")).to_have_text("Goal: Ship it")
                expect(card.locator(".rv-steplist")).to_contain_text("waiting for Bor")
                rv_shot("review-projects-stuck-desktop.png")
                card.locator(".rv-addnext").fill(f"rv-next {tag}")
                card.locator(".rv-addnext").press("Enter")
                wait_for(lambda: (rv_srv(f"rv-next {tag}") or {}).get("parent_id") == rv["stuck"], what="next step added to the stuck project")
                expect(card).not_to_have_class(re.compile(r"\bstuck\b"))
                expect(card.locator(".rv-steplist li.nx")).to_contain_text(f"rv-next {tag}")
                dlg.locator(".rv-proj .rv-goal").click()  # the field is gone; the keys work again
                page.keyboard.press("Enter")  # Looks good
                expect(card.locator(".rv-title")).to_contain_text(f"rv-proj {tag}")
                expect(card.locator(".rv-title .apill")).to_have_text("Work")
                expect(card.locator(".rv-steplist li.nx")).to_have_text(re.compile(f"rv-pstep {tag}"))
                rv_shot("review-projects-desktop.png")
                page.keyboard.press("o")  # Open to edit: the project screen, with the way back
                expect(dlg).not_to_be_visible()
                expect(page.locator("#list-name")).to_have_text(f"rv-proj {tag}")
                page.click("[data-act=back-review]")
                expect(dlg).to_be_visible()
                expect(card.locator(".rv-title")).to_contain_text(f"rv-proj {tag}")
                page.keyboard.press("s")  # Move to Someday
                wait_for(lambda: rv_srv(f"rv-proj {tag}")["state"] == "later", what="project moved to Someday")
                expect(card.locator(".rv-title")).to_contain_text(f"rv-dproj {tag}")
                page.keyboard.press("u")  # Back undoes it
                wait_for(lambda: rv_srv(f"rv-proj {tag}")["state"] == "normal", what="Back brings the project back")
                expect(card.locator(".rv-title")).to_contain_text(f"rv-proj {tag}")
                page.keyboard.press("Enter")
                expect(card.locator(".rv-title")).to_contain_text(f"rv-dproj {tag}")
                dlg.locator("[data-act=rv-pdone]").click()  # Project done: the project and its open steps
                wait_for(lambda: rv_srv(f"rv-dproj {tag}")["done"] and rv_srv(f"rv-dstep {tag}")["done"], what="project and its step done")
                for _ in range(80):
                    if not dlg.locator(".rv-proj").count():
                        break
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(60)
                expect(dlg.locator(".rv-empty .rv-title")).to_contain_text("reviewed ✓")
                page.keyboard.press("Enter")  # Next step
                rv_step("waiting")

            check("review: step 2 Projects: next step on a stuck card, Looks good, Open to edit and back, Someday, done; Back undoes", rv_projects)

            def rv_waiting():
                dlg = rv_dlg()
                rv_step("waiting")
                expect(rv_row(f"rv-wait {tag}").locator("small")).to_contain_text("Waiting for Ana")
                expect(rv_row(f"rv-stuck-w {tag}").locator("small")).to_contain_text(f"◧ rv-stuck {tag}")  # steps too
                rv_shot("review-waiting-desktop.png")
                rv_row(f"rv-wait {tag}").locator("[data-act=wait-got]").click()  # Got it: done
                wait_for(lambda: rv_srv(f"rv-wait {tag}")["done"], what="Got it marks it done")
                expect(rv_row(f"rv-wait {tag}").locator(".rv-did")).to_contain_text("Done")
                rv_row(f"rv-wait {tag}").locator("[data-act=rv-undo]").click()
                wait_for(lambda: not rv_srv(f"rv-wait {tag}")["done"], what="Undo")
                rv_row(f"rv-wait {tag}").locator("[data-act=wait-got]").click()
                wait_for(lambda: rv_srv(f"rv-wait {tag}")["done"], what="Got it again")
                rv_row(f"rv-wait2 {tag}").locator("[data-act=wait-chase]").click()  # Chased: follow up in a week
                week = page.evaluate("(() => { const d = new Date(); d.setDate(d.getDate() + 7); return d.toLocaleDateString('sv'); })()")
                wait_for(lambda: rv_srv(f"rv-wait2 {tag}")["state_date"] == week, what="Chased sets the follow-up a week out")
                assert rv_srv(f"rv-wait2 {tag}")["state"] == "waiting"
                expect(rv_row(f"rv-wait2 {tag}").locator(".rv-did")).to_contain_text("Follow up")
                page.keyboard.press("Enter")
                rv_step("someday")

            check("review: step 3 Waiting: Got it marks done, Chased moves the follow-up a week out; Undo", rv_waiting)

            def rv_someday():
                dlg = rv_dlg()
                rv_step("someday")
                expect(rv_row(f"rv-sproj {tag}").locator("[data-act=some-active]")).to_have_text("Make active")
                expect(rv_row(f"rv-sstep {tag}")).to_have_count(0)  # goes with its project
                rv_shot("review-someday-desktop.png")
                rv_row(f"rv-some {tag}").locator("[data-act=some-active]").click()
                wait_for(lambda: rv_srv(f"rv-some {tag}")["state"] == "normal", what="someday task is To do again")
                rv_row(f"rv-sproj {tag}").locator("[data-act=some-active]").click()
                wait_for(lambda: rv_srv(f"rv-sproj {tag}")["state"] == "normal", what="someday project active again")
                expect(rv_row(f"rv-sproj {tag}").locator(".rv-did")).to_contain_text("Active again")
                page.keyboard.press("Enter")
                rv_step("focus")

            check("review: step 4 Someday: make a task and a project active again", rv_someday)

            def rv_focus():
                dlg = rv_dlg()
                rv_step("focus")
                limit = rv["limit"]
                title = dlg.locator(".rv-pick .rv-title")
                expect(title).to_have_text(f"Pick what you commit to this week: {limit - 2} of {limit}")
                single = dlg.locator(".rv-pickrow", has_text=f"rv-single {tag}")
                step = dlg.locator(".rv-pickrow", has_text=f"rv-pstep {tag}")
                expect(step).to_contain_text(f"◧ rv-proj {tag}")
                single.click()
                wait_for(lambda: f"rv-single {tag}" in gtd_focus(), what="a star puts the task in Focus")
                step.click()  # a project's next action stars the project
                wait_for(lambda: f"rv-proj {tag}" in gtd_focus(), what="the project in Focus")
                expect(step).to_have_attribute("aria-pressed", "true")
                expect(title).to_have_text(f"Pick what you commit to this week: {limit} of {limit}")
                rv_shot("review-focus-desktop.png")
                some = dlg.locator(".rv-pickrow", has_text=f"rv-some {tag}")  # To do again since step 4
                expect(some).to_have_attribute("aria-disabled", "true")
                some.click(force=True)  # aria-disabled: a tap says why
                expect(dlg.locator(".rv-msg")).to_contain_text("Focus is full")
                assert f"rv-some {tag}" not in gtd_focus()
                single.click()  # the star comes off
                wait_for(lambda: f"rv-single {tag}" not in gtd_focus(), what="star off")
                t0 = rv_now()
                page.keyboard.press("Enter")  # Finish review
                expect(dlg).not_to_be_visible()
                wait_for(lambda: (rv_me()["last_review_at"] or 0) >= t0 - 2000, what="last_review_at set on the server")
                expect(page.locator("#review-badge")).to_have_count(0)
                api.c.patch(f"/api/items/{rv['proj']}", json={"focus": False}).raise_for_status()
                api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()

            check("review: step 5 Focus: star next actions up to the limit; Finish sets last_review_at and the badge goes", rv_focus)

            def rv_snooze():
                rv_due_settings()
                gtd_reload()
                dlg = rv_dlg()
                expect(dlg).to_be_visible(timeout=10000)
                dlg.locator("[data-act=review-snooze]").click()
                expect(dlg).not_to_be_visible()
                expect(page.locator("#review-badge")).to_have_count(0)
                want = page.evaluate("(() => { const d = new Date(); d.setDate(d.getDate() + 1); d.setHours(0, 0, 0, 0); return d.getTime(); })()")
                wait_for(lambda: abs((rv_me()["review_snoozed_until"] or 0) - want) < 60000, what="snoozed until tomorrow at the review time")
                gtd_reload()
                page.wait_for_timeout(1500)
                expect(dlg).not_to_be_visible()
                expect(page.locator("#review-badge")).to_have_count(0)
                # the snooze runs out: badge and automatic opening are back
                api.c.patch("/api/me", json={"review_snoozed_until": rv_now() - 1000}).raise_for_status()
                gtd_reload()
                expect(dlg).to_be_visible(timeout=10000)
                page.keyboard.press("Escape")
                expect(page.locator("#review-badge")).to_be_visible()

            check("review: snooze hides it until tomorrow, then it comes back", rv_snooze)

            def rv_catchup():
                for n, age in ((1, 35), (2, 50)):
                    rv_item(f"rv-cu{n} {tag}", age_days=age)
                other = api.c.post("/api/lists", json={"name": f"RV-old {tag}", "kind": "tasks"}).json()["id"]
                rv_item(f"rv-cu3 {tag}", age_days=45, list_id=other)
                rv_item(f"rv-cu4 {tag}", age_days=45, list_id=rv_me()["inbox_id"])  # the Inbox is step 1, not the catch-up
                rv_due_settings(last_review_at=rv_now() - 30 * DAY_MS)
                gtd_reload()
                dlg = rv_dlg()
                expect(dlg).to_be_visible(timeout=10000)
                expect(dlg.locator(".rv-steps li")).to_have_text(["Catch-up", "1. Inbox", "2. Projects", "3. Waiting", "4. Someday", "5. Focus"])
                rv_step("catchup")
                cu = dlg.locator(".rv-catchup")
                expect(cu.locator(".rv-sample", has_text=f"rv-cu4 {tag}")).to_have_count(0)
                g = cu.locator(".rv-group", has=page.locator("h3", has_text=f"GTD {tag}"))
                expect(g.locator("[data-act=catchup-later]")).to_have_text("Move all to Someday")
                expect(g.locator("[data-act=catchup-keep]")).to_have_text("Keep all")
                rv_shot("review-catchup-desktop.png")
                g.locator("[data-act=catchup-later]").click()
                wait_for(lambda: all(rv_srv(f"rv-cu{n} {tag}")["state"] == "later" for n in (1, 2)), what="Move all to Someday")
                assert rv_srv(f"rv-cu1 {tag}")["state_date"] is None
                g.locator("[data-act=catchup-undo]").click()
                wait_for(lambda: all(rv_srv(f"rv-cu{n} {tag}")["state"] == "normal" for n in (1, 2)), what="Undo")
                g.locator("[data-act=catchup-later]").click()
                wait_for(lambda: rv_srv(f"rv-cu1 {tag}")["state"] == "later", what="Move all to Someday again")
                g2 = cu.locator(".rv-group", has=page.locator("h3", has_text=f"RV-old {tag}"))
                g2.locator("[data-act=catchup-keep]").click()
                wait_for(lambda: rv_srv(f"rv-cu3 {tag}")["touched_at"] > rv_now() - 60000, what="Keep all re-stamps the tasks")
                assert rv_srv(f"rv-cu3 {tag}")["state"] == "normal"
                page.keyboard.press("Enter")  # on to the five steps
                rv_step("inbox")
                expect(dlg.locator(".rv-count")).to_have_text("Step 1 of 5")
                page.keyboard.press("Escape")

            check("review: catch-up after 21 days: stale tasks by list, Move all to Someday or Keep all, then the five steps", rv_catchup)

            def rv_entry_points():
                api.c.patch("/api/me", json={"review_enabled": False}).raise_for_status()
                gtd_reload()
                dlg = rv_dlg()
                page.wait_for_timeout(500)
                expect(dlg).not_to_be_visible()
                expect(page.locator("#review-badge")).to_have_count(0)
                page.locator("#add-input").blur()
                page.keyboard.press("Shift+R")  # off: R does nothing
                page.wait_for_timeout(500)
                expect(dlg).not_to_be_visible()
                api.c.patch("/api/me", json={"review_enabled": True, "last_review_at": rv_now()}).raise_for_status()  # on, not due
                gtd_reload()
                page.locator("#add-input").blur()
                for _ in range(20):  # the reload paints from the device first; R works once the sync brought "on"
                    page.keyboard.press("Shift+R")
                    if dlg.is_visible():
                        break
                    page.wait_for_timeout(250)
                expect(dlg).to_be_visible()
                page.keyboard.press("Escape")
                open_menu(page)
                page.click("#dlg-lists [data-act=review]")
                expect(dlg).to_be_visible()
                page.keyboard.press("Escape")
                # settings page
                open_menu(page)
                page.click("#dlg-lists [data-act=settings]")
                page.click("#dlg-sub [data-page=review]")
                form = page.locator("#dlg-sub [data-form=review]")
                form.locator("input[name=review-on]").check()
                form.locator("select[name=review-day]").select_option("2")
                form.locator("input[name=review-time]").fill("09:15")
                form.locator("button[type=submit]").click()
                wait_for(lambda: (rv_me()["review_enabled"], rv_me()["review_day"], rv_me()["review_time"]) == (True, 2, "09:15"), what="settings saved on the server")
                expect(page.locator("#dlg-sub [data-msg=review]")).to_contain_text("Tuesday at 09:15")
                esc_all(page)
                api.c.patch("/api/me", json={"review_enabled": False}).raise_for_status()  # keep the later checks undisturbed
                gtd_reload()
                page.set_viewport_size({"width": 390, "height": 844})

            check("review: R key, menu entry and the settings page", rv_entry_points)

            # ----- Suggestions in Clarify -----
            sg = {}

            def sg_put(iid, body):
                api.c.put(f"/api/items/{iid}/suggestion", json=body).raise_for_status()

            def sg_srv(iid):
                return next((i for i in api.items() if i["id"] == iid), None)

            def sg_marks():
                page.set_viewport_size({"width": 1280, "height": 800})
                me = cl_me()
                api.c.patch("/api/me", json={"lists_wizard_at": int(time.time() * 1000), "focus_limit": 0, "review_enabled": False}).raise_for_status()
                inbox, tasks = me["inbox_id"], me["tasks_id"] or api.c.post("/api/me/tasks").json()["id"]
                for i in api.items():  # only this check's items in the Inbox
                    if i["list_id"] == inbox and not i["deleted"] and not i["done"] and not i["parent_id"]:
                        api.c.delete(f"/api/items/{i['id']}")
                sg["proj"] = sub_add(f"SG proj {tag}", list_id=tasks, kind="project", name=f"SG proj {tag}")
                sub_add(f"sg-p1 {tag}", parent=sg["proj"], list_id=tasks)
                for k in ("task", "step", "trash", "none"):
                    sg[k] = sub_add(f"s-{k} {tag}", list_id=inbox)
                sg_put(sg["task"], {"kind": "task", "text": f"Suggested text {tag}", "state": "later", "area": "work", "why": "Not urgent", "by": "claude"})
                sg_put(sg["step"], {"kind": "step", "project_id": sg["proj"], "state": "normal", "first": True, "by": "claude"})
                sg_put(sg["trash"], {"kind": "trash", "why": f"Same as s-task {tag}", "by": "claude"})
                gtd_reload()
                cl_open_inbox()
                dlg = cl_dlg()
                card = dlg.locator(".cl-item .cl-t")
                expect(card).to_have_text(f"s-task {tag}")
                opt = dlg.locator(".cl-opt[data-kind=task]")
                expect(opt).to_have_class(re.compile(r"\bsel\b.*\bsugg\b"))
                expect(opt.locator(".cl-sugg")).to_have_text("suggested")
                expect(dlg.locator(".cl-sugg")).to_have_count(1)
                expect(dlg.locator(".cl-why")).to_have_text("Suggested by Claude: Not urgent")
                expect(dlg.locator("#cl-text")).to_have_value(f"Suggested text {tag}")
                expect(dlg.locator("#cl-text")).to_have_class(re.compile(r"\bsugg\b"))
                for q in ("[data-state=later]", "[data-area=work]"):
                    expect(dlg.locator(q)).to_have_attribute("aria-pressed", "true")
                    expect(dlg.locator(q)).to_have_class(re.compile(r"\bsugg\b"))
                expect(dlg.locator("[data-state=normal]")).not_to_have_class(re.compile(r"\bsugg\b"))
                page.keyboard.press("Enter")  # confirming applies it
                t = wait_for(lambda: (sg_srv(sg["task"]) or {}).get("list_id") == tasks and sg_srv(sg["task"]), what="suggested task saved")
                assert (t["text"], t["state"], t["state_date"], t["area"], t["suggestion"]) == (f"Suggested text {tag}", "later", None, "work", None), t
                expect(card).to_have_text(f"s-step {tag}")
                expect(dlg.locator(".cl-opt.sel[data-kind=step] .cl-sugg")).to_have_count(1)
                expect(dlg.locator(f"[data-proj='{sg['proj']}']")).to_have_attribute("aria-pressed", "true")
                expect(dlg.locator("[data-first]")).to_have_attribute("aria-pressed", "true")
                expect(dlg.locator(".cl-why")).to_have_text("Suggested by Claude.")
                page.keyboard.press("Enter")
                wait_for(lambda: (sg_srv(sg["step"]) or {}).get("parent_id") == sg["proj"], what="suggested step saved")
                expect(card).to_have_text(f"s-trash {tag}")
                expect(dlg.locator(".cl-opt.sel[data-kind=trash] .cl-sugg")).to_have_count(1)
                expect(dlg.locator(".cl-why")).to_contain_text(f"Same as s-task {tag}")
                page.keyboard.press("2")  # changing it: the mark stays on the suggested choice
                expect(dlg.locator(".cl-opt.sel[data-kind=task]")).to_have_count(1)
                expect(dlg.locator(".cl-opt.sugg[data-kind=trash]")).to_have_count(1)
                page.keyboard.press("7")
                page.keyboard.press("Enter")
                wait_for(lambda: (sg_srv(sg["trash"]) or {}).get("deleted"), what="suggested trash")
                expect(card).to_have_text(f"s-none {tag}")
                expect(dlg.locator(".cl-sugg, .cl-why")).to_have_count(0)  # no suggestion: nothing marked
                expect(dlg.locator(".cl-opt.sel[data-kind=task]")).to_have_count(1)
                sg_put(sg["none"], {"kind": "reference", "area": "personal", "by": "claude"})  # arrives while it is open
                expect(dlg.locator(".cl-opt.sel[data-kind=reference] .cl-sugg")).to_have_count(1, timeout=15000)
                expect(dlg.locator("[data-area=personal]")).to_have_attribute("aria-pressed", "true")
                page.keyboard.press("Enter")
                expect(dlg).not_to_be_visible()
                r = wait_for(lambda: (sg_srv(sg["none"]) or {}).get("kind") == "reference" and sg_srv(sg["none"]), what="suggested reference")
                assert (r["list_id"], r["area"], r["suggestion"]) == (tasks, "personal", None), r

            check("suggest: a suggestion is preselected and marked in Clarify, with its reason; Enter applies it; one arriving live fills the choice", sg_marks)

            def sg_request():
                # The chat service waits on the bridge (pytest covers it, it needs a key); here none is online.
                try:
                    assert api.c.post("/api/agent/suggest").json() == {"queued": False, "reason": "offline"}
                    sg["cmd"] = sub_add(f"s-cmd {tag}", list_id=cl_me()["inbox_id"])
                    gtd_reload()
                    cl_open_inbox()
                    expect(cl_dlg().locator(".cl-sugg")).to_have_count(0)
                    page.keyboard.press("Escape")
                finally:
                    api.c.patch("/api/me", json={"focus_limit": 5}).raise_for_status()
                    page.set_viewport_size({"width": 390, "height": 844})

            check("suggest: Clarify opens without the chat service; its request is declined while none is online", sg_request)

            # ----- pure GTD: Focus and Today are off by default -----
            def pure_gtd():
                from datetime import date, timedelta
                t = date.today()
                tasks = api.c.post("/api/me/tasks").json()["id"]
                api.c.patch("/api/me", json={"focus_on": False, "today_on": False}).raise_for_status()
                assert api.c.get("/api/me").json()["focus_on"] is False
                names = {k: f"pg-{k} {tag}" for k in ("plain", "late", "today", "soon")}
                for k, due in (("plain", None), ("late", t - timedelta(days=3)), ("today", t), ("soon", t + timedelta(days=5))):
                    body = {"id": str(uuid.uuid4()), "list_id": tasks, "text": names[k]}
                    if due:
                        body["due"] = due.isoformat()
                    api.c.post("/api/items", json=body).raise_for_status()
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    page.goto(base + "#today")  # a link to Today opens Next
                    safe_reload(page)
                    expect(page.locator("#list-name")).to_have_text("Next", timeout=10000)
                    side = page.locator("#side-lists .menu-btn .name")
                    expect(side.filter(has_text=re.compile("^(Today|Focus)$"))).to_have_count(0)
                    expect(side.filter(has_text=re.compile("^Next$"))).to_have_count(1)
                    # late and due-today first (by date), with their due dates; later dates keep their place
                    expect(row(page, names["late"])).to_be_visible()
                    texts = page.locator("#items .row .t").all_inner_texts()
                    assert texts.index(names["late"]) < texts.index(names["today"]) < texts.index(names["plain"]), texts
                    assert texts.index(names["today"]) < texts.index(names["soon"]), texts
                    expect(row(page, names["late"]).locator(".due.late")).to_be_visible()
                    expect(row(page, names["today"]).locator(".due.today")).to_be_visible()
                    # f does nothing, no star, no Focus in the menu or the editor
                    gtd_key(names["plain"], "f")
                    page.wait_for_timeout(500)
                    expect(row(page, names["plain"]).locator(".focusmark")).to_have_count(0)
                    assert names["plain"] not in [i["text"] for i in api.c.get("/api/focus").json()]
                    row(page, names["plain"]).locator(".t").click(button="right")
                    expect(page.locator(".ctxm-item", has_text="Waiting")).to_be_visible()
                    expect(page.locator(".ctxm-item", has_text="Focus")).to_have_count(0)
                    page.keyboard.press("Escape")
                    row(page, names["plain"]).locator(".t").click()
                    expect(page.locator("#dlg-edit")).to_be_visible()
                    expect(page.locator("#dlg-edit [data-chip=focus]")).to_have_count(0)
                    page.keyboard.press("Escape")
                    # Settings: Focus limit page is gone, switches are off
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    expect(page.locator("#dlg-sub [data-page=focus]")).to_have_count(0)
                    page.click("#dlg-sub [data-page=lists]")
                    for k in ("today_on", "focus_on"):
                        expect(page.locator(f"#dlg-sub [data-screen-set={k}] [data-v=false]")).to_have_attribute("aria-pressed", "true")
                    gtd_shot("pure-gtd-settings.png")
                    esc_all(page)
                    gtd_shot("pure-gtd-next.png")
                    # phone: Inbox, Next, Projects, Lists
                    page.set_viewport_size({"width": 390, "height": 844})
                    expect(page.locator("#tabs .tab .tab-t")).to_have_text(["Inbox", "Next", "Projects", "Lists"])
                    gtd_shot("pure-gtd-phone.png")
                    # on again from Settings: the screens and the f key are back
                    page.set_viewport_size({"width": 1280, "height": 800})
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=lists]")
                    page.locator("#dlg-sub [data-screen-set=today_on] [data-v=true]").click()
                    page.locator("#dlg-sub [data-screen-set=focus_on] [data-v=true]").click()
                    wait_for(lambda: api.c.get("/api/me").json()["today_on"] and api.c.get("/api/me").json()["focus_on"], what="screens on")
                    esc_all(page)
                    expect(side.filter(has_text=re.compile("^Today$"))).to_have_count(1)
                    expect(side.filter(has_text=re.compile("^Focus$"))).to_have_count(1)
                    safe_reload(page)
                    expect(page.locator("#list-name")).not_to_have_text("Lists", timeout=10000)
                    gtd_open("Today")
                    texts = page.locator("#items .row .t").all_inner_texts()
                    assert names["late"] in texts and names["today"] in texts and names["soon"] not in texts, texts
                    gtd_open("Next")
                    gtd_key(names["plain"], "f")
                    expect(row(page, names["plain"]).locator(".focusmark")).to_be_visible()
                    gtd_key(names["plain"], "f")
                    expect(row(page, names["plain"]).locator(".focusmark")).to_have_count(0)
                finally:
                    api.c.patch("/api/me", json={"focus_on": True, "today_on": True}).raise_for_status()
                    page.set_viewport_size({"width": 390, "height": 844})

            check("pure GTD: Focus and Today off by default; Next shows what is due first; on again from Settings", pure_gtd)

            # ----- simple style: lists and tasks only -----
            def simple_style():
                tasks = api.c.post("/api/me/tasks").json()["id"]
                shop_id = next(l["id"] for l in api.c.get("/api/lists").json() if l["name"] == shop)
                api.c.patch("/api/me", json={"style": "simple"}).raise_for_status()
                page.evaluate(f"localStorage.setItem('todo-prefs', JSON.stringify({{tabList: '{shop_id}'}}))")
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    safe_reload(page)
                    expect(page.locator("#list-name")).to_have_text(shop, timeout=10000)  # opens on the pinned list
                    names = page.locator("#side-lists .menu-li .name")
                    expect(names.filter(has_text=re.compile("^(Today|Focus|Next|Reference)$"))).to_have_count(0)
                    for n in ("Inbox", "Tasks", "Projects"):
                        expect(names.filter(has_text=re.compile(f"^{n}$"))).to_have_count(1)
                    expect(page.locator("#side-areas")).to_be_hidden()
                    gtd_shot("simple-desktop.png")
                    # a link to a hidden screen opens the start list
                    page.goto(base + "#next")
                    safe_reload(page)
                    expect(page.locator("#list-name")).to_have_text(shop, timeout=10000)
                    # a task added in a list goes to that list; in Tasks to the Tasks list; in the Inbox to the Inbox
                    add(page, f"sm-shop {tag}")
                    wait_for(lambda: (api.item(f"sm-shop {tag}") or {}).get("list_id") == shop_id, what="item in the shopping list")
                    page.locator("#side-lists .menu-btn", has=page.locator(".name", has_text=re.compile("^Tasks$"))).click()
                    expect(page.locator("#list-name")).to_have_text("Tasks")
                    add(page, f"sm-task {tag}")
                    wait_for(lambda: (api.item(f"sm-task {tag}") or {}).get("list_id") == tasks, what="item in Tasks")
                    synced(page, f"sm-task {tag}")
                    # no state actions: menu, key w
                    row(page, f"sm-task {tag}").scroll_into_view_if_needed()
                    page.wait_for_timeout(100)  # a scroll closes the menu: let it finish first
                    row(page, f"sm-task {tag}").locator(".t").click(button="right")
                    expect(page.locator(".ctxm-item", has_text="Complete")).to_be_visible()
                    for gone in ("Waiting", "Later", "Focus"):
                        expect(page.locator(".ctxm-item", has_text=gone)).to_have_count(0)
                    page.keyboard.press("Escape")
                    gtd_key(f"sm-task {tag}", "w")
                    page.wait_for_timeout(400)
                    expect(page.locator("#dlg-lists[open]")).to_have_count(0)
                    page.locator("#side-lists .menu-btn", has=page.locator(".name", has_text=re.compile("^Inbox$"))).click()
                    expect(page.locator("#list-name")).to_have_text("Inbox")
                    add(page, f"sm-in {tag}")
                    wait_for(lambda: (api.item(f"sm-in {tag}") or {}).get("list_id") == api.c.post("/api/sync", json={"since": 0, "pull": True, "changes": []}).json()["inbox_id"], what="item in the Inbox")
                    expect(page.locator("[data-act=clarify]")).to_have_count(0)
                    # Settings: the style switch on top; no Today, Focus or Next rows; no review, areas or Focus pages
                    open_menu(page)
                    expect(page.locator("#dlg-lists [data-act=review]")).to_have_count(0)
                    page.click("#dlg-lists [data-act=settings]")
                    for k in ("focus", "areas", "review"):
                        expect(page.locator(f"#dlg-sub [data-page={k}]")).to_have_count(0)
                    page.click("#dlg-sub [data-page=lists]")
                    expect(page.locator("#dlg-sub [data-screen-set=style] [data-v=simple]")).to_have_attribute("aria-pressed", "true")
                    for k in ("today_on", "focus_on"):
                        expect(page.locator(f"#dlg-sub [data-screen-set={k}]")).to_have_count(0)
                    expect(page.locator("#dlg-sub [data-pref=next]")).to_have_count(0)
                    gtd_shot("simple-settings.png")
                    esc_all(page)
                    # phone bar: Inbox, the start list, Tasks, Projects, Lists
                    page.set_viewport_size({"width": 390, "height": 844})
                    expect(page.locator("#tabs .tab .tab-t")).to_have_text(["Inbox", shop, "Tasks", "Projects", "Lists"])
                    page.evaluate("localStorage.removeItem('todo-prefs')")  # no pinned list: opens on Lists
                    safe_reload(page)
                    expect(page.locator("#list-name")).to_have_text("Lists", timeout=10000)
                    # back to GTD: everything is there again, nothing was changed
                    page.set_viewport_size({"width": 1280, "height": 800})
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    page.click("#dlg-sub [data-page=lists]")
                    page.locator("#dlg-sub [data-screen-set=style] [data-v=gtd]").click()
                    wait_for(lambda: api.c.get("/api/me").json()["style"] == "gtd", what="style gtd")
                    esc_all(page)
                    names = page.locator("#side-lists .menu-li .name")
                    for n in ("Today", "Focus", "Next"):
                        expect(names.filter(has_text=re.compile(f"^{n}$"))).to_have_count(1)
                finally:
                    api.c.patch("/api/me", json={"style": "gtd"}).raise_for_status()
                    page.evaluate("localStorage.removeItem('todo-prefs')")
                    page.set_viewport_size({"width": 390, "height": 844})

            check("simple style: bar, opens on the pinned list, hidden screens, add in lists, back to GTD", simple_style)

            # ----- Contexts (places) -----
            cx = {}
            CX = [{"key": "office", "name": "Office"}, {"key": "ratece", "name": "Rateče"}, {"key": "home", "name": "Home"}]

            def cx_srv(text):
                return next((i for i in api.items() if i["text"] == text and not i["deleted"]), None)

            def cx_rows(text):
                return page.locator("#items .row .t", has_text=text)

            def cx_pick(k):
                page.click(f"#items .ctx-sw [data-ctx='{k}']")
                expect(page.locator(f"#items .ctx-sw [data-ctx='{k}']")).to_have_attribute("aria-pressed", "true")

            def cx_settings():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    api.c.patch("/api/me", json={"contexts": None, "areas": None}).raise_for_status()
                    t = cx["tasks"] = api.c.post("/api/me/tasks").json()["id"]
                    gtd_reload()
                    gtd_open("Next actions")
                    expect(page.locator("#items .ctx-sw")).to_have_count(0)  # no contexts: nothing to see
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    expect(page.locator("#dlg-sub [data-sum=contexts]")).to_have_text("None")
                    page.click("#dlg-sub [data-page=contexts]")
                    form = page.locator("#dlg-sub [data-form=contexts]")
                    for name in ("Home", "Rateče", "Office"):
                        form.locator("input[name=context-new]").fill(name)
                        form.locator("input[name=context-new]").press("Enter")
                    expect(form.locator("input[name=context-name]")).to_have_count(3)
                    gtd_shot("ctx-settings.png")
                    form.locator(".area-row[data-key=office] [data-act=context-up]").click()
                    form.locator(".area-row[data-key=office] [data-act=context-up]").click()
                    # every change is saved at once, there is no Save button
                    wait_for(lambda: [c["name"] for c in api.c.get("/api/me").json()["contexts"] or []] == ["Office", "Home", "Rate\u010de"], what="places saved")
                    expect(form.locator("[data-msg=contexts]")).to_contain_text("Saved: Office, Home, Rate\u010de")
                    expect(form.locator("button[type=submit]")).to_have_count(0)
                    gtd_shot("ctx-settings.png")
                    api.c.patch("/api/me", json={"contexts": CX}).raise_for_status()
                    esc_all(page)
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: Settings adds, reorders and saves places (UTF-8 names); no chips without any", cx_settings)

            def cx_next():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    t = cx["tasks"]
                    sub_add(f"cx-office {tag}", list_id=t, context="office", area="work")
                    sub_add(f"cx-office-p {tag}", list_id=t, context="office", area="personal")
                    sub_add(f"cx-home {tag}", list_id=t, context="home", area="work")
                    sub_add(f"cx-any {tag}", list_id=t, area="work")
                    cx["proj"] = sub_add(f"cx-proj {tag}", list_id=t, kind="project", name=f"cx-proj {tag}", area="work")
                    sub_add(f"cx-step {tag}", cx["proj"], list_id=t, context="ratece")  # a step has its own place
                    api.c.patch("/api/me", json={"contexts": CX, "areas": None}).raise_for_status()
                    gtd_reload()
                    gtd_open("Next actions")
                    expect(page.locator("#items .ctx-sw .ctx-n")).to_have_text(["All", "Office", "Rateče", "Home"])
                    for x in ("office", "office-p", "home", "any", "step"):
                        expect(cx_rows(f"cx-{x} {tag}")).to_have_count(1)
                    expect(row(page, f"cx-office {tag}").locator(".ctx-tag")).to_have_text("Office")
                    expect(row(page, f"cx-any {tag}").locator(".ctx-tag")).to_have_count(0)
                    gtd_shot("ctx-next-desktop.png")
                    cx_pick("office")
                    for x, n in (("office", 1), ("office-p", 1), ("any", 1), ("home", 0), ("step", 0)):
                        expect(cx_rows(f"cx-{x} {tag}")).to_have_count(n)
                    expect(row(page, f"cx-office {tag}").locator(".ctx-tag")).to_have_count(0)  # the chip says it
                    cx_pick("ratece")
                    expect(cx_rows(f"cx-step {tag}")).to_have_count(1)
                    expect(cx_rows(f"cx-office {tag}")).to_have_count(0)
                    # it is remembered on this device and combines with the area switch
                    gtd_reload()
                    gtd_open("Next actions")
                    expect(page.locator("#items .ctx-sw [data-ctx=ratece]")).to_have_attribute("aria-pressed", "true")
                    cx_pick("office")
                    page.click("#side-areas [data-scope='personal']")
                    expect(cx_rows(f"cx-office-p {tag}")).to_have_count(1)
                    expect(cx_rows(f"cx-office {tag}")).to_have_count(0)
                    expect(cx_rows(f"cx-any {tag}")).to_have_count(0)
                    page.click("#side-areas [data-scope='']")
                    cx_pick("")
                    # Waiting and Someday have the same chips
                    page.locator(".ntab[data-ntab=waiting]").click()
                    expect(page.locator("#items .ctx-sw .ctx-n")).to_have_count(4)
                    gtd_open("Next actions")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: Next chips show a place plus anywhere items; remembered; combine with the area switch", cx_next)

            def cx_set():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    gtd_open("Next actions")
                    # editor: chip with key c
                    row(page, f"cx-any {tag}").locator("[data-act=edit]").click()
                    sheet = page.locator("#dlg-edit")
                    expect(sheet).to_be_visible()
                    sheet.locator("[data-chip=context]").click()
                    sheet.locator("[data-pick='context:home']").click()
                    expect(sheet.locator("[data-chip=context] .sc-label")).to_have_text("Home")
                    sheet.locator("[data-act=save]").click()
                    wait_for(lambda: cx_srv(f"cx-any {tag}")["context"] == "home", what="context set in the editor")
                    row(page, f"cx-any {tag}").locator("[data-act=edit]").click()
                    sheet.focus()
                    page.keyboard.press("c")  # the key opens the picks
                    expect(sheet.locator("[data-pick='context-none']")).to_be_visible()
                    sheet.locator("[data-pick='context-none']").click()
                    sheet.locator("[data-act=save]").click()
                    wait_for(lambda: not cx_srv(f"cx-any {tag}").get("context"), what="context cleared in the editor")
                    # right-click menu, with the key c
                    row(page, f"cx-any {tag}").locator(".t").click(button="right")
                    page.locator(".ctxm-item", has_text="Context").click()
                    page.locator(".ctxm-item", has_text="Rateče").click()
                    wait_for(lambda: cx_srv(f"cx-any {tag}")["context"] == "ratece", what="context set from the menu")
                    # Clarify
                    me = cl_me()
                    api.c.patch("/api/me", json={"lists_wizard_at": 1}).raise_for_status()
                    for old in api.items():  # an empty Inbox, so Clarify starts at this item
                        if old["list_id"] == me["inbox_id"] and not old["deleted"]:
                            api.c.delete(f"/api/items/{old['id']}")
                    sub_add(f"cx-inbox {tag}", list_id=me["inbox_id"])
                    gtd_reload()
                    gtd_open("Inbox")
                    page.locator("[data-act=clarify]").click()
                    dlg = cl_dlg()
                    expect(dlg).to_be_visible()
                    for _ in range(15):
                        if dlg.locator(".cl-item .cl-t").inner_text() == f"cx-inbox {tag}":
                            break
                        dlg.locator("[data-act=cl-skip]").click()
                        page.wait_for_timeout(150)
                    page.keyboard.press("2")
                    dlg.locator("[data-ctx=ratece]").click()
                    expect(dlg.locator("[data-ctx=ratece]")).to_have_attribute("aria-pressed", "true")
                    page.keyboard.press("Enter")
                    wait_for(lambda: cx_srv(f"cx-inbox {tag}")["context"] == "ratece", what="context set in Clarify")
                    esc_all(page)
                    # a removed place keeps its key on the items and shows under All only
                    api.c.patch("/api/me", json={"contexts": [c for c in CX if c["key"] != "ratece"]}).raise_for_status()
                    assert cx_srv(f"cx-any {tag}")["context"] == "ratece"
                    api.c.patch("/api/me", json={"contexts": CX}).raise_for_status()
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: set in the editor (key c), the right-click menu and Clarify", cx_set)

            def cx_pick_keys():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    sub_add(f"cx-keys {tag}", list_id=cx["tasks"])
                    gtd_reload()
                    gtd_open("Next actions")
                    sheet = page.locator("#dlg-edit")
                    # A key pressed before the sheet's first frame: opening must not take the focus back.
                    row(page, f"cx-keys {tag}").locator("[data-act=edit]").evaluate("""async (b) => {
                        b.click();
                        document.querySelector('#dlg-edit').dispatchEvent(new KeyboardEvent('keydown', { key: 'c', bubbles: true, cancelable: true }));
                        await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
                    }""")
                    expect(sheet.locator("[data-pick='context-none']")).to_be_focused()
                    page.keyboard.press("c")  # closes the row
                    expect(sheet.locator("[data-pick]")).to_have_count(0)
                    page.keyboard.press("Escape")
                    # The same for e: the text field keeps the focus.
                    row(page, f"cx-keys {tag}").locator("[data-act=edit]").evaluate("""async (b) => {
                        b.click();
                        await null;  // a real key comes in its own task
                        document.querySelector('#dlg-edit').dispatchEvent(new KeyboardEvent('keydown', { key: 'e', bubbles: true, cancelable: true }));
                        await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
                    }""")
                    expect(sheet.locator(".sh-text")).to_be_focused()
                    page.keyboard.press("Escape")
                    label = lambda chip: sheet.locator(f"[data-chip={chip}] .sc-label")
                    page.keyboard.press("c")
                    expect(sheet.locator("[data-pick='context-none']")).to_be_focused()
                    gtd_shot("ctx-pick-keys.png")
                    page.keyboard.press("2")  # a number picks at once
                    expect(label("context")).to_have_text(CX[1]["name"])
                    expect(sheet).to_be_focused()
                    page.keyboard.press("c")  # opens on the current choice; j and Enter take the next one
                    expect(sheet.locator(f"[data-pick='context:{CX[1]['key']}']")).to_be_focused()
                    page.keyboard.press("j")
                    page.keyboard.press("Enter")
                    expect(label("context")).to_have_text(CX[2]["name"])
                    page.keyboard.press("c")
                    page.keyboard.press("0")
                    expect(label("context")).to_have_text("Context")
                    page.keyboard.press("a")  # the other rows work the same way
                    page.keyboard.press("2")
                    expect(label("area")).to_have_text("Personal")
                    page.keyboard.press("w")
                    page.keyboard.press("2")
                    expect(label("state")).to_have_text("Waiting")
                    expect(sheet.locator("input[name=waiting-for]")).to_be_focused()
                    page.keyboard.type("Bor 2")  # numbers in a field are text
                    page.keyboard.press("Enter")
                    expect(label("state")).to_have_text("Waiting: Bor 2")
                    page.keyboard.press("w")  # focus came back to the sheet
                    page.keyboard.press("1")
                    expect(label("state")).to_have_text("State")
                    page.keyboard.press("c")
                    page.keyboard.press("1")
                    page.keyboard.press("Control+Enter")
                    wait_for(lambda: next(x for x in api.items() if x["text"] == f"cx-keys {tag}")["context"] == CX[0]["key"], what="context set with keys")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("sheet keys: numbers, j/k and Enter choose in the picks (contexts, area, state)", cx_pick_keys)

            def cx_new_place():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    api.c.patch("/api/me", json={"contexts": None}).raise_for_status()
                    t = api.c.post("/api/me/tasks").json()["id"]
                    sub_add(f"cx-new {tag}", list_id=t)
                    gtd_reload()
                    gtd_open("Next actions")
                    sheet = page.locator("#dlg-edit")
                    ctx = lambda: next(x for x in api.items() if x["text"] == f"cx-new {tag}").get("context")
                    names = lambda: [c["name"] for c in api.c.get("/api/me").json()["contexts"] or []]
                    for name, how in (("Rate\u010de", "enter"), ("Office", "add"), ("Home", "save")):
                        row(page, f"cx-new {tag}").locator("[data-act=edit]").click()
                        sheet.locator("[data-chip=context]").click()  # there with no places too
                        sheet.locator("input[name=context-new]").fill(name)
                        if how == "enter":
                            gtd_shot("ctx-new-place.png")
                            sheet.locator("input[name=context-new]").press("Enter")
                        elif how == "add":
                            sheet.locator("[data-pick=context-add]").click()
                        if how != "save":  # Save takes text that is still in the field
                            expect(sheet.locator("[data-chip=context] .sc-label")).to_have_text(name)
                        sheet.locator("[data-act=save]").click()
                        key = {"Rate\u010de": "ratece"}.get(name, name.lower())
                        wait_for(lambda: ctx() == key and name in names(), what=f"{name} added and set")
                    assert names() == ["Rate\u010de", "Office", "Home"], names()
                    expect(page.locator("#items .ctx-sw .asw-b")).to_have_count(4)
                finally:
                    api.c.patch("/api/me", json={"contexts": CX}).raise_for_status()
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: a new place typed in the editor (Enter, Add, Save) is added and set", cx_new_place)

            # ----- word suggestions: the unfinished word at the caret offers places, projects, lists, stores, tags -----
            sg = {}

            def sg_setup():
                if "list" in sg:
                    return
                sg["list"] = api.c.post("/api/lists", json={"name": f"Sug {tag}", "kind": "tasks"}).json()["id"]
                sg["shop"] = api.c.post("/api/lists", json={"name": f"SugShop {tag}", "kind": "shopping"}).json()["id"]
                sg["tasks"] = api.c.post("/api/me/tasks").json()["id"]
                sg["proj"] = sub_add(f"Holiday plan {tag}", list_id=sg["tasks"], kind="project", name=f"Holiday plan {tag}")

            def sg_frames():  # the sheet takes the focus again in its first frame; keys must come after it
                page.evaluate("new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))")

            def sg_item(text):
                return next((x for x in api.items() if x["text"] == text and not x["deleted"]), None)

            def sg_open(name):
                api.c.patch("/api/me", json={"contexts": CX}).raise_for_status()
                sg_setup()
                gtd_reload()
                gtd_open(name)

            def sug_add_box():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    sg_open(f"Sug {tag}")
                    open_add(page)
                    inp = page.locator("#add-input")
                    dlg = page.locator("#dlg-quick")
                    row_ = page.locator("#sug .sug-b")
                    page.keyboard.type(f"{tag} call Ana hom")
                    expect(row_.first).to_contain_text("Home")
                    expect(row_.first).to_have_attribute("data-hi", "1")
                    expect(row_.first.locator(".sug-tab")).to_be_visible()
                    gtd_shot("sug-add.png")
                    page.keyboard.press("Tab")
                    expect(inp).to_have_value(f"{tag} call Ana")
                    expect(inp).to_be_focused()
                    expect(page.locator("#sug")).to_be_hidden()
                    expect(page.locator("#chips [data-pend=context]")).to_contain_text("Home")
                    page.keyboard.press("Enter")
                    wait_for(lambda: (sg_item(f"{tag} call Ana") or {}).get("context") == "home", what="context from the suggestion")
                    expect(page.locator("#chips [data-pend]")).to_have_count(0)
                    # second best: ArrowDown + Tab; a project makes the new item a step of it
                    page.keyboard.type(f"{tag} call Bob ho")
                    expect(row_.nth(0)).to_contain_text("Home")
                    expect(row_.nth(1)).to_contain_text("Holiday plan")
                    page.keyboard.press("ArrowDown")
                    expect(row_.nth(1)).to_have_attribute("data-hi", "1")
                    page.keyboard.press("ArrowDown")  # wraps (two matches here, or more with other projects)
                    page.keyboard.press("ArrowUp")
                    expect(row_.nth(1)).to_have_attribute("data-hi", "1")
                    page.keyboard.press("Tab")
                    expect(page.locator("#chips [data-pend=project]")).to_contain_text("Holiday plan")
                    page.keyboard.press("Enter")
                    wait_for(lambda: (sg_item(f"{tag} call Bob") or {}).get("parent_id") == sg["proj"], what="step of the picked project")
                    assert sg_item(f"{tag} call Bob")["list_id"] == sg["tasks"]
                    # no pick: the text stays as written, no context; Enter never takes a suggestion
                    page.keyboard.type("call home")
                    expect(row_.first).to_contain_text("Home")
                    page.keyboard.press("Enter")
                    wait_for(lambda: sg_item("call home") is not None, what="call home added")
                    assert not sg_item("call home").get("context") and sg_item("call home")["list_id"] == sg["list"], sg_item("call home")
                    # Esc hides the row for this word and keeps the window; with no row it closes as before
                    page.keyboard.type(f"{tag} xx hom")
                    expect(row_.first).to_be_visible()
                    page.keyboard.press("Escape")
                    expect(page.locator("#sug")).to_be_hidden()
                    expect(dlg).to_be_visible()
                    expect(inp).to_have_value(f"{tag} xx hom")
                    page.keyboard.press("e")
                    expect(page.locator("#sug")).to_be_hidden()
                    page.keyboard.press("Backspace")
                    page.keyboard.press("Backspace")
                    expect(page.locator("#sug")).to_be_hidden()  # still the same word
                    page.keyboard.type(" ho")
                    expect(row_.first).to_be_visible()  # a new word shows the row again
                    page.keyboard.press("Escape")
                    page.keyboard.press("Escape")
                    expect(dlg).to_be_hidden()
                    # diacritics: "ratec" finds Rateče; More... carries the pick into the task window
                    open_add(page)
                    page.keyboard.type(f"{tag} visit ratec")
                    expect(row_.first).to_contain_text("Rateče")
                    page.keyboard.press("Tab")
                    page.locator("#chips [data-more]").click()
                    sheet = page.locator("#dlg-edit")
                    expect(sheet.locator("[data-chip=context] .sc-label")).to_have_text("Rateče")
                    expect(sheet.locator("textarea[name=text]")).to_have_value(f"{tag} visit")
                    sheet.locator("[data-act=save]").click()
                    wait_for(lambda: (sg_item(f"{tag} visit") or {}).get("context") == "ratece", what="context carried into the new-item window")
                finally:
                    page.evaluate("document.getElementById('dlg-quick')?.close()")
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: word suggestions in the add box (Tab, arrows, Esc, Rateče, More)", sug_add_box)

            def sug_task_window():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    sg_open(f"Sug {tag}")
                    sub_add(f"{tag} sug-e", list_id=sg["list"])
                    gtd_reload()
                    gtd_open(f"Sug {tag}")
                    sheet = page.locator("#dlg-edit")
                    ta = sheet.locator("textarea[name=text]")
                    row(page, f"{tag} sug-e").locator("[data-act=edit]").click()
                    expect(page.locator("#dlg-edit")).to_be_focused()  # shortcut mode starts in the first frame
                    sg_frames()
                    page.keyboard.press("e")
                    page.keyboard.type(" hom")
                    row_ = sheet.locator(".sug-b")
                    expect(row_.first).to_contain_text("Home")
                    expect(row_.first).to_have_attribute("data-hi", "1")
                    gtd_shot("sug-edit.png")
                    page.keyboard.press("Tab")
                    expect(ta).to_have_value(f"{tag} sug-e")
                    expect(ta).to_be_focused()
                    expect(sheet.locator("[data-chip=context] .sc-label")).to_have_text("Home")
                    expect(sheet.locator(".sug")).to_be_hidden()
                    # Esc hides the row and keeps the window
                    page.keyboard.type(" offi")  # Home is set now and is not offered again
                    expect(row_.first).to_contain_text("Office")
                    page.keyboard.press("Escape")
                    expect(sheet.locator(".sug")).to_be_hidden()
                    expect(sheet).to_be_visible()
                    for _ in range(5):
                        page.keyboard.press("Backspace")
                    # the project: second suggestion for "ho" is not needed, "holi" finds it
                    page.keyboard.type(" holi")
                    expect(row_.first).to_contain_text("Holiday plan")
                    page.keyboard.press("Tab")
                    expect(sheet.locator("[data-chip=project] .sc-label")).to_contain_text("Holiday plan")
                    expect(ta).to_have_value(f"{tag} sug-e")
                    sheet.locator("[data-act=save]").click()
                    wait_for(lambda: (sg_item(f"{tag} sug-e") or {}).get("context") == "home" and sg_item(f"{tag} sug-e").get("parent_id") == sg["proj"], what="context and project saved")
                finally:
                    page.keyboard.press("Escape")
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: word suggestions in the task window (context, project, Esc)", sug_task_window)

            def sug_shopping():
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    sg_open(f"SugShop {tag}")
                    open_add(page)
                    inp = page.locator("#add-input")
                    row_ = page.locator("#sug .sug-b")
                    page.keyboard.type(f"{tag} milk hof")
                    expect(row_.first).to_contain_text("Hofer")
                    expect(page.locator("#chips [data-store='Hofer']")).to_have_count(0)  # not shown twice
                    gtd_shot("sug-shop.png")
                    page.keyboard.press("Tab")
                    expect(inp).to_have_value(f"{tag} milk")
                    expect(page.locator("#chips [data-store='Hofer']")).to_have_attribute("aria-pressed", "true")
                    page.keyboard.press("Enter")
                    wait_for(lambda: (sg_item(f"{tag} milk") or {}).get("store") == "Hofer", what="store from the suggestion")
                    page.evaluate("document.getElementById('dlg-quick')?.close()")
                    # in the task window
                    sub_add(f"{tag} bread", list_id=sg["shop"])
                    gtd_reload()
                    gtd_open(f"SugShop {tag}")
                    row(page, f"{tag} bread").locator("[data-act=edit]").click()
                    sheet = page.locator("#dlg-edit")
                    expect(sheet).to_be_focused()
                    sg_frames()
                    page.keyboard.press("e")
                    page.keyboard.type(" lid")
                    expect(sheet.locator(".sug-b").first).to_contain_text("Lidl")
                    page.keyboard.press("Tab")
                    expect(sheet.locator("[data-chip=store] .sc-label")).to_have_text("Lidl")
                    expect(sheet.locator("textarea[name=text]")).to_have_value(f"{tag} bread")
                    sheet.locator("[data-act=save]").click()
                    wait_for(lambda: (sg_item(f"{tag} bread") or {}).get("store") == "Lidl", what="store set in the task window")
                finally:
                    page.evaluate("document.getElementById('dlg-quick')?.close()")
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: word suggestions for stores (add box and task window)", sug_shopping)

            def sug_phone():
                api.c.patch("/api/me", json={"contexts": CX}).raise_for_status()
                sg_setup()
                tctx = p.chromium.launch_persistent_context(
                    tempfile.mkdtemp(), headless=not a.headed, viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
                try:
                    tp = tctx.new_page()
                    login(tp, base, a.user, a.password)
                    tp.wait_for_timeout(1000)  # the boot sync
                    tp.locator("#tabs [data-tab=lists]").tap()
                    tp.locator("#items .lists-screen .menu-li", has=tp.locator(".name", has_text=f"Sug {tag}")).first.locator(".menu-btn").tap()
                    expect(tp.locator("#list-name")).to_have_text(f"Sug {tag}")
                    inp = tp.locator("#add-input")
                    inp.tap()
                    tp.keyboard.type(f"{tag} tap ho")
                    row_ = tp.locator("#sug .sug-b")
                    expect(row_.first).to_contain_text("Home")
                    expect(row_.nth(1)).to_contain_text("Holiday plan")
                    expect(tp.locator("#sug .sug-tab")).to_be_hidden()  # no Tab key on a phone
                    shots = os.environ.get("GTD_SHOTS")
                    if shots:
                        os.makedirs(shots, exist_ok=True)
                        tp.emulate_media(color_scheme="dark")
                        tp.wait_for_timeout(200)
                        tp.screenshot(path=str(Path(shots) / "sug-phone.png"))
                        tp.emulate_media(color_scheme="light")
                    fits = tp.evaluate("""() => { const r = document.querySelector('#sug').getBoundingClientRect();
                      return [document.documentElement.scrollWidth <= innerWidth, r.left >= 0, r.right <= innerWidth + 1]; }""")
                    assert fits == [True, True, True], fits
                    row_.nth(1).tap()  # the project: tapping takes it and the field keeps the focus
                    expect(inp).to_have_value(f"{tag} tap")
                    expect(inp).to_be_focused()
                    expect(tp.locator("#chips [data-pend=project]")).to_be_visible()
                    tp.locator("#chips [data-pend=project]").tap()  # the x takes it back
                    expect(tp.locator("#chips [data-pend]")).to_have_count(0)
                    tp.keyboard.type(" ho")
                    expect(row_.first).to_be_visible()
                    tp.locator("#add-form [type=submit]").tap()  # added as typed; no suggestions left behind
                    expect(inp).to_have_value("")
                    expect(row_).to_have_count(0)
                finally:
                    tctx.close()

            check("contexts: word suggestions on a phone (tap, nothing overflows)", sug_phone)

            def sug_hour():
                page.set_viewport_size({"width": 1280, "height": 800})
                local_hm = "(s) => { const d = new Date(s); return d.getHours() * 100 + d.getMinutes(); }"
                try:
                    sg_open(f"Sug {tag}")
                    open_add(page)
                    inp = page.locator("#add-input")
                    row_ = page.locator("#sug .sug-b")
                    # "at 3" is 15:00; the row offers 03:00 while the caret is at the end of the phrase
                    page.keyboard.type(f"{tag} hour-a call Ana at 3")
                    expect(row_).to_have_count(1)
                    expect(row_.first.locator(".sug-n")).to_have_text("03:00")
                    expect(row_.first.locator(".sug-k")).to_have_text("time")
                    expect(row_.first).to_have_attribute("data-kind", "time")
                    gtd_shot("hour-add.png")
                    page.keyboard.press("Enter")  # Enter ignores the row
                    wait_for(lambda: (sg_item(f"{tag} hour-a call Ana") or {}).get("remind_at"), what="reminder at 15:00")
                    assert page.evaluate(local_hm, sg_item(f"{tag} hour-a call Ana")["remind_at"]) == 1500
                    # more typing: the row goes away; Esc hides it
                    open_add(page)
                    page.keyboard.type(f"{tag} hour-b call Bob at 9")
                    expect(row_.locator(".sug-n")).to_have_text("21:00")
                    page.keyboard.type(" ")
                    expect(row_).to_have_count(0)
                    page.keyboard.press("Backspace")
                    expect(row_).to_have_count(1)
                    page.keyboard.press("Escape")
                    expect(row_).to_have_count(0)
                    expect(page.locator("#dlg-quick")).to_be_visible()
                    page.keyboard.press("Backspace")
                    page.keyboard.type("9")
                    expect(row_).to_have_count(1)
                    # Tab rewrites the text to the explicit hour; no row is offered for it
                    page.keyboard.press("Tab")
                    expect(inp).to_have_value(f"{tag} hour-b call Bob at 21:00")
                    expect(inp).to_be_focused()
                    expect(row_).to_have_count(0)
                    page.keyboard.press("Enter")
                    wait_for(lambda: (sg_item(f"{tag} hour-b call Bob") or {}).get("remind_at"), what="reminder at 21:00")
                    assert page.evaluate(local_hm, sg_item(f"{tag} hour-b call Bob")["remind_at"]) == 2100
                    # the add box with "at 3" and Tab: 03:00
                    open_add(page)
                    page.keyboard.type(f"{tag} hour-c call Eva at 3")
                    page.keyboard.press("Tab")
                    expect(inp).to_have_value(f"{tag} hour-c call Eva at 03:00")
                    page.keyboard.press("Enter")
                    wait_for(lambda: (sg_item(f"{tag} hour-c call Eva") or {}).get("remind_at"), what="reminder at 03:00")
                    assert page.evaluate(local_hm, sg_item(f"{tag} hour-c call Eva")["remind_at"]) == 300
                    # words next to a date phrase are still suggested ("at 3 hom": the row is for the word)
                    open_add(page)
                    page.keyboard.type(f"{tag} at 3 hom")
                    expect(row_.first).to_contain_text("Home")
                    page.keyboard.press("Escape")
                    page.keyboard.press("Escape")
                    # the task window: same row, same Tab
                    sub_add(f"{tag} hour-d", list_id=sg["list"])
                    gtd_reload()
                    gtd_open(f"Sug {tag}")
                    sheet = page.locator("#dlg-edit")
                    ta = sheet.locator("textarea[name=text]")
                    row(page, f"{tag} hour-d").locator("[data-act=edit]").click()
                    expect(page.locator("#dlg-edit")).to_be_focused()
                    sg_frames()
                    page.keyboard.press("e")
                    page.keyboard.type(" at 3")
                    srow = sheet.locator(".sug-b")
                    expect(srow).to_have_count(1)
                    expect(srow.first.locator(".sug-n")).to_have_text("03:00")
                    page.keyboard.press("Tab")
                    expect(ta).to_have_value(f"{tag} hour-d at 03:00")
                    expect(ta).to_be_focused()
                    expect(sheet.locator(".sug")).to_be_hidden()
                    sheet.locator("[data-act=save]").click()
                    wait_for(lambda: (sg_item(f"{tag} hour-d") or {}).get("remind_at"), what="reminder at 03:00 from the task window")
                    assert page.evaluate(local_hm, sg_item(f"{tag} hour-d")["remind_at"]) == 300
                finally:
                    page.evaluate("document.getElementById('dlg-quick')?.close()")
                    page.keyboard.press("Escape")
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: word suggestions for an hour without am/pm", sug_hour)

            def new_version_button():
                # a page that had a controller at load: a new service worker taking over shows the button
                shots = os.environ.get("GTD_SHOTS")

                def shot(tp, name, scheme):
                    if not shots:
                        return
                    os.makedirs(shots, exist_ok=True)
                    tp.emulate_media(color_scheme=scheme)
                    tp.wait_for_timeout(200)
                    tp.screenshot(path=str(Path(shots) / name))
                    tp.emulate_media(color_scheme="light")

                def covers(tp):
                    """Rectangles of the button and of the add box, tabs and header controls that it overlaps."""
                    return tp.evaluate("""() => {
                      const b = document.querySelector('#new-version').getBoundingClientRect();
                      const hit = (sel) => [...document.querySelectorAll(sel)].filter((e) => e.offsetParent !== null || getComputedStyle(e).position === 'fixed').filter((e) => {
                        const r = e.getBoundingClientRect(), box = e.closest('#side-lists')?.getBoundingClientRect();
                        const top = Math.max(r.top, box?.top ?? 0), bottom = Math.min(r.bottom, box?.bottom ?? Infinity);  // the part not scrolled away
                        return r.width && bottom > top && r.left < b.right && r.right > b.left && top < b.bottom && bottom > b.top;
                      }).map((e) => e.id || e.className);
                      return hit('#add-form, #add-input, #add-open, #tabs, #tabs button, #title-btn, #mini, #side button');
                    }""")

                try:
                    page.set_viewport_size({"width": 1280, "height": 800})
                    gtd_reload()
                    wait_for(lambda: page.evaluate("navigator.serviceWorker.controller !== null"), what="service worker controls the page")
                    safe_reload(page)  # this load had a controller
                    expect(page.locator("#add-open, #add-input").first).to_be_visible()
                    expect(page.locator("#new-version")).to_have_count(0)
                    page.evaluate("navigator.serviceWorker.dispatchEvent(new Event('controllerchange'))")
                    btn = page.locator("#new-version")
                    expect(btn).to_be_visible()
                    expect(btn).to_have_text("New version: reload")
                    assert covers(page) == [], covers(page)
                    shot(page, "newver-laptop-dark.png", "dark")
                    shot(page, "newver-laptop-light.png", "light")
                    # a second change does not add a second button; a modal dialog covers it and it is there afterwards
                    page.evaluate("navigator.serviceWorker.dispatchEvent(new Event('controllerchange'))")
                    expect(btn).to_have_count(1)
                    open_add(page)
                    page.keyboard.press("Escape")
                    page.evaluate("document.getElementById('dlg-quick')?.close()")
                    expect(btn).to_be_visible()
                    btn.click(timeout=3000)  # nothing in the way after the dialog
                    # clicking reloads (and the new page starts without the button)
                    page.wait_for_load_state("load")
                    expect(page.locator("#new-version")).to_have_count(0)
                    # 390 px
                    page.set_viewport_size({"width": 390, "height": 844})
                    wait_for(lambda: page.evaluate("navigator.serviceWorker.controller !== null"), what="service worker controls the page")
                    page.evaluate("navigator.serviceWorker.dispatchEvent(new Event('controllerchange'))")
                    expect(page.locator("#new-version")).to_be_visible()
                    assert covers(page) == [], covers(page)
                    box = page.locator("#new-version").bounding_box()
                    assert box["x"] >= 0 and box["x"] + box["width"] <= 390, box
                    shot(page, "newver-phone-dark.png", "dark")
                    shot(page, "newver-phone-light.png", "light")
                    page.evaluate("window.__keep = 1")
                    page.locator("#new-version").click()
                    wait_for(lambda: page.evaluate("window.__keep === undefined"), what="the button reloaded the page")
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

                # no controller at load (first visit, or no service worker): no button
                tctx = p.chromium.launch_persistent_context(
                    tempfile.mkdtemp(), headless=not a.headed, viewport={"width": 390, "height": 844}, service_workers="block")
                try:
                    tp = tctx.new_page()
                    login(tp, base, a.user, a.password)
                    tp.wait_for_timeout(500)
                    assert tp.evaluate("navigator.serviceWorker.controller === null")
                    tp.evaluate("navigator.serviceWorker.dispatchEvent(new Event('controllerchange'))")
                    tp.wait_for_timeout(300)
                    expect(tp.locator("#new-version")).to_have_count(0)
                finally:
                    tctx.close()

            check("new version: a button shows when a new service worker takes over a controlled page, and reloads", new_version_button)

            def cx_hidden_and_phone():
                try:
                    page.set_viewport_size({"width": 390, "height": 844})
                    gtd_reload()
                    page.locator("#tabs [data-tab=next]").click()
                    expect(page.locator("#items .ctx-sw .asw-b")).to_have_count(4)
                    gtd_shot("ctx-next-phone.png")
                    # Simple style: no chips, no label, no Settings page
                    api.c.patch("/api/me", json={"style": "simple"}).raise_for_status()
                    safe_reload(page)
                    page.set_viewport_size({"width": 1280, "height": 800})
                    expect(page.locator(".ctx-sw")).to_have_count(0)
                    expect(page.locator(".ctx-tag")).to_have_count(0)
                    open_menu(page)
                    page.click("#dlg-lists [data-act=settings]")
                    expect(page.locator("#dlg-sub [data-page=contexts]")).to_have_count(0)
                    esc_all(page)
                finally:
                    api.c.patch("/api/me", json={"style": "gtd", "contexts": None}).raise_for_status()
                    safe_reload(page)
                    page.set_viewport_size({"width": 390, "height": 844})

            check("contexts: phone layout; hidden in Simple style", cx_hidden_and_phone)

            # ----- Keys g / c, counts on the context chips, from a task to its project -----
            def keys_goto():
                CXK = [{"key": "office", "name": "Office"}, {"key": "ratece", "name": "Rateče"}, {"key": "home", "name": "Home"},
                       {"key": "hisa", "name": "Hiša"}, {"key": "atelje", "name": "Atelje"}]  # Hiša clashes with Home, Atelje starts with a
                t = api.c.post("/api/me/tasks").json()["id"]
                made = []

                def mk(label, parent=None, **extra):
                    made.append(sub_add(f"{label} {tag}", parent, list_id=t, **extra))
                    return made[-1]

                def on(tab):
                    expect(page.locator(f".ntab[data-ntab={tab}]")).to_have_attribute("aria-selected", "true")

                def chip(k):
                    return page.locator(f"#items .ctx-sw [data-ctx='{k}']")

                def keys(*ks):
                    for k in ks:
                        page.keyboard.press(k)

                def cursor():
                    return page.locator("#items .row.kcur")

                def in_project(name, step):
                    expect(page.locator("#list-name")).to_have_text(f"{name} {tag}")
                    expect(page.locator("#items [data-group=steps]")).to_be_visible()
                    expect(cursor()).to_have_attribute("data-id", step)
                    expect(cursor()).to_be_in_viewport()
                    expect(page.locator("dialog[open]")).to_have_count(0)

                def check_counts():
                    for tab in ("next", "waiting", "someday"):
                        keys("g", tab[0])
                        on(tab)
                        total = page.locator(f".ntab[data-ntab={tab}] .count").inner_text()
                        expect(chip("").locator(".count")).to_have_text(total)
                        for k in ("", *(c["key"] for c in CXK)):
                            n = int(chip(k).locator(".count").inner_text())
                            chip(k).click()
                            expect(chip(k)).to_have_attribute("aria-pressed", "true")
                            expect(page.locator("#items .row[data-id]")).to_have_count(n)
                        chip("").click()

                page.set_viewport_size({"width": 1440, "height": 900})
                try:
                    api.c.patch("/api/me", json={"contexts": CXK, "areas": None}).raise_for_status()
                    proj = mk("kg-proj", kind="project", name=f"kg-proj {tag}", area="work")
                    step = mk("kg-step", proj, context="ratece")
                    wstep = mk("kg-wstep", proj, state="waiting", context="home")
                    park = mk("kg-park", kind="project", name=f"kg-park {tag}", state="later", area="work")
                    single = mk("kg-single", context="office", area="personal")
                    mk("kg-any", area="work")
                    mk("kg-hisa", context="hisa")
                    mk("kg-wait", state="waiting", context="atelje")
                    mk("kg-some", state="later", context="office")
                    gtd_reload()
                    gtd_open("Inbox")
                    keys("g", "n")
                    expect(page.locator("#list-name")).to_have_text("Next")
                    on("next")
                    keys("g", "w")
                    on("waiting")
                    keys("g", "s")
                    on("someday")
                    keys("g", "n")
                    on("next")
                    expect(page.locator(".ntab kbd")).to_have_text(["g n", "g w", "g s"])
                    expect(page.locator(".ntab kbd").first).to_be_visible()
                    expect(page.locator(".ctx-sw kbd")).to_have_text(["c a", "c o", "c r", "c h", "c i", "c t"])
                    expect(chip("ratece").locator("kbd")).to_be_visible()

                    # gg is still the first item; an unknown second key and Escape do nothing but end the prefix
                    keys("j", "j", "j")
                    first = page.locator("#items .row[data-id]").first
                    expect(first).not_to_have_class(re.compile(r"\bkcur\b"))
                    keys("g", "g")
                    expect(first).to_have_class(re.compile(r"\bkcur\b"))
                    keys("g", "j")
                    expect(first).to_have_class(re.compile(r"\bkcur\b"))
                    keys("g", "Escape", "j")
                    expect(first).not_to_have_class(re.compile(r"\bkcur\b"))
                    keys("g")
                    page.wait_for_timeout(1700)  # timed out: the next key is on its own
                    keys("k")
                    expect(first).to_have_class(re.compile(r"\bkcur\b"))

                    for k, ctx_key in (("r", "ratece"), ("h", "home"), ("i", "hisa"), ("t", "atelje"), ("o", "office"), ("a", "")):
                        keys("c", k)
                        expect(chip(ctx_key)).to_have_attribute("aria-pressed", "true")
                        expect(page.locator("dialog[open]")).to_have_count(0)  # the second key did not add, edit or delete

                    check_counts()
                    page.click("#side-areas [data-scope='personal']")
                    check_counts()
                    page.click("#side-areas [data-scope='']")

                    # counts follow the items
                    keys("g", "n")
                    before = int(chip("office").locator(".count").inner_text())
                    mk("kg-office2", context="office")
                    page.evaluate("window.dispatchEvent(new Event('online'))")
                    expect(chip("office").locator(".count")).to_have_text(str(before + 1), timeout=15000)

                    # a click on the project name opens the project with the task as the cursor
                    name = row(page, f"kg-step {tag}").locator(".crumb-p")
                    expect(name).to_have_text(f"kg-proj {tag}")
                    name.click()
                    in_project("kg-proj", step)
                    expect(cursor()).to_be_focused()

                    # g p from a row of another tab; on a row without a project only a note
                    keys("g", "w")
                    row(page, f"kg-wstep {tag}").focus()
                    keys("g", "p")
                    in_project("kg-proj", wstep)
                    keys("g", "n")
                    row(page, f"kg-single {tag}").focus()
                    keys("g", "p")
                    expect(page.locator("#toast")).to_contain_text("Not in a project")
                    on("next")
                    keys("g", "s")
                    row(page, f"kg-park {tag}").focus()
                    keys("g", "p")
                    expect(page.locator("#list-name")).to_have_text(f"kg-park {tag}")

                    # search: the project name in a result, also when the area switch would hide the project
                    keys("g", "n")
                    page.click("#side-areas [data-scope='personal']")
                    keys("/")
                    page.fill("#dlg-search .sr-in", f"kg-step {tag}")
                    page.locator("#dlg-search .crumb-p").click()
                    in_project("kg-proj", step)
                    expect(page.locator("#side-areas [data-scope='']")).to_have_attribute("aria-pressed", "true")

                    # help, and Next switched off
                    keys("?")
                    for x in ("g n / g w / g s", "g p", "c then a letter"):
                        expect(page.locator("#dlg-keys")).to_contain_text(x)
                    keys("Escape")
                    page.evaluate("localStorage.setItem('todo-prefs', JSON.stringify({next: false}))")
                    gtd_reload()
                    gtd_open("Inbox")
                    keys("g", "n", "g", "w", "g", "s")
                    expect(page.locator("#list-name")).to_have_text("Inbox")
                    page.evaluate("localStorage.removeItem('todo-prefs')")

                    # phone: no key labels; a tap on the name opens the project, a long press selects
                    pctx = fast(p.chromium.launch(headless=not a.headed).new_context(
                        viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))
                    try:
                        ph = pctx.new_page()
                        login(ph, base, a.user, a.password)
                        ph.locator("#tabs [data-tab=next]").click()
                        expect(ph.locator("#items .ctx-sw .count")).to_have_count(6)
                        expect(ph.locator("#items kbd.kh")).to_have_count(9)
                        for k in ph.locator("#items kbd.kh").all():
                            expect(k).to_be_hidden()
                        name = row(ph, f"kg-step {tag}").locator(".crumb-p")
                        name.scroll_into_view_if_needed()
                        box = name.bounding_box()
                        ph.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                        ph.mouse.down()
                        ph.wait_for_timeout(700)
                        ph.mouse.up()
                        expect(ph.locator("#selbar")).to_be_visible()
                        expect(ph.locator("#list-name")).to_have_text("Next")
                        ph.locator("#selbar [data-sel=cancel]").click()
                        expect(ph.locator("#selbar")).to_be_hidden()
                        ph.wait_for_timeout(300)
                        row(ph, f"kg-step {tag}").locator(".crumb-p").tap()
                        expect(ph.locator("#list-name")).to_have_text(f"kg-proj {tag}")
                        expect(ph.locator("#items .row.kcur")).to_have_attribute("data-id", step)
                        expect(ph.locator("dialog[open]")).to_have_count(0)
                    finally:
                        pctx.browser.close()
                finally:
                    page.evaluate("localStorage.removeItem('todo-prefs')")
                    api.c.patch("/api/me", json={"contexts": None}).raise_for_status()
                    for iid in reversed(made):
                        api.c.delete(f"/api/items/{iid}")
                    gtd_reload()
                    page.set_viewport_size({"width": 390, "height": 844})

            check("keys: g n/w/s, c contexts, chip counts, project name and g p", keys_goto)

            # ----- Bulk store in the selection bar -----
            def bulk_store():
                page.set_viewport_size({"width": 390, "height": 844})
                shop_id = next(l["id"] for l in api.c.get("/api/lists").json() if l["name"] == shop)
                texts = [f"bs-{k} {tag}" for k in "abc"]
                for t in texts:
                    api.c.post("/api/items", json={"id": str(uuid.uuid4()), "list_id": shop_id, "text": t}).raise_for_status()
                api.c.post("/api/items", json={"id": str(uuid.uuid4()), "list_id": shop_id, "text": f"bs-d {tag}", "store": "Spar"}).raise_for_status()
                gtd_reload()
                open_list(page, shop)
                nostore = page.locator("section.group[data-store='No store']")
                for t in texts:
                    expect(nostore.locator(".t", has_text=t)).to_have_count(1)

                def lpress(text):
                    body = row(page, text).locator(".body")
                    body.evaluate("e => e.scrollIntoView({block: 'center'})")
                    body.hover()
                    page.mouse.down()
                    page.wait_for_timeout(700)
                    page.mouse.up()

                lpress(texts[0])
                for t in texts[1:]:
                    row(page, t).locator(".body").click()
                expect(page.locator("#sel-n")).to_have_text("3 selected")
                btn = page.locator("#selbar [data-sel=store]")
                expect(btn).to_be_visible()
                box = page.locator("#selbar").bounding_box()
                assert box["x"] >= 0 and box["x"] + box["width"] <= 390 + 1, box  # the bar fits
                last = page.locator("#selbar [data-sel=delete]").bounding_box()
                assert last["x"] + last["width"] <= 390, last
                gtd_shot("store-bar.png")
                btn.click()
                expect(page.locator("#sel-store-list [data-store-pick='']")).to_be_visible()
                expect(page.locator("#sel-store-list [data-store-pick=Lidl]")).to_be_visible()
                gtd_shot("store-picker.png")
                page.locator("#sel-store-list [data-store-pick=Lidl]").click()
                wait_for(lambda: all(api.item(t)["store"] == "Lidl" for t in texts), what="three items in Lidl")
                lidl = page.locator("section.group[data-store=Lidl]")
                for t in texts:
                    expect(lidl.locator(".t", has_text=t)).to_have_count(1)
                    expect(nostore.locator(".t", has_text=t)).to_have_count(0)
                expect(page.locator("#selbar")).to_be_hidden()
                page.locator("#toast button").click()  # one Undo for all three
                wait_for(lambda: all(not api.item(t)["store"] for t in texts), what="Undo clears the store")
                # key s on a selection, a new store, then "No store" again
                lpress(texts[0])
                row(page, texts[1]).locator(".body").click()
                page.keyboard.press("s")
                page.locator("#sel-store-list").wait_for()
                page.locator("#dlg-lists input[name=store]").fill("Tus")
                page.locator("#dlg-lists input[name=store]").press("Enter")
                wait_for(lambda: all(api.item(t)["store"] == "Tus" for t in texts[:2]), what="new store set with key s")
                assert not api.item(texts[2])["store"]
                lpress(texts[0])
                page.locator("#selbar [data-sel=store]").click()
                page.locator("#sel-store-list [data-store-pick='']").click()
                wait_for(lambda: not api.item(texts[0])["store"], what="No store clears it")
                # a list without stores: no Store button
                api.c.post("/api/items", json={"id": str(uuid.uuid4()), "list_id": api.c.get("/api/me").json()["inbox_id"], "text": f"bs-in {tag}"}).raise_for_status()
                gtd_reload()
                open_list(page, "Inbox")
                synced(page, f"bs-in {tag}")
                lpress(f"bs-in {tag}")
                expect(page.locator("#selbar")).to_be_visible()
                expect(page.locator("#selbar [data-sel=store]")).to_be_hidden()
                page.keyboard.press("s")
                expect(page.locator("#sel-store-list")).to_have_count(0)
                page.keyboard.press("Escape")

            check("bulk store: select items in No store, set a store in one go (Undo, key s, new store); no button elsewhere", bulk_store)

            # ----- Phone layout -----
            ph = {}

            def ph_seed():
                me = cl_me()
                now = int(time.time() * 1000)
                api.c.patch("/api/me", json={"lists_wizard_at": now, "review_enabled": True, "last_review_at": now}).raise_for_status()
                inbox, tasks = me["inbox_id"], me["tasks_id"] or api.c.post("/api/me/tasks").json()["id"]
                for i in api.items():  # only this section's items in the Inbox
                    if i["list_id"] == inbox and not i["deleted"] and not i["done"] and not i["parent_id"]:
                        api.c.delete(f"/api/items/{i['id']}")
                ph.update(inbox=inbox, tasks=tasks)
                ph["in"] = [sub_add(f"ph-in{n} {tag}", list_id=inbox) for n in range(3)]
                ph["proj"] = sub_add(f"PH proj {tag}", list_id=tasks, kind="project", name=f"PH proj {tag}")
                sub_add(f"ph-p1 {tag}", parent=ph["proj"], list_id=tasks)
                ph["some"] = sub_add(f"ph-some {tag}", list_id=tasks, state="later")

            def ph_page(tctx):
                tp = tctx.new_page()
                login(tp, base, a.user, a.password)
                tp.wait_for_timeout(1000)  # the boot sync
                return tp

            def ph_ctx():
                return fast(p.chromium.launch_persistent_context(
                    tempfile.mkdtemp(), headless=not a.headed, viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True))

            def ph_tabs():
                ph_seed()
                tctx = ph_ctx()
                try:
                    tp = ph_page(tctx)
                    tabs = tp.locator("#tabs")
                    expect(tabs).to_be_visible()
                    expect(tp.locator("#dock-menu")).to_be_hidden()
                    expect(tabs.locator(".tab")).to_have_count(5)  # Inbox, Today, Next, Projects, Lists
                    expect(tabs.locator(".tab-t")).to_have_text(["Inbox", "Today", "Next", "Projects", "Lists"])
                    bb, add = tabs.bounding_box(), tp.locator("#add-form").bounding_box()
                    assert bb["y"] + bb["height"] > 844 - 12 and add["y"] < bb["y"], (bb, add)  # at the bottom, under the add field
                    for t in tabs.locator(".tab").all():
                        assert t.bounding_box()["height"] >= 48, t.bounding_box()
                    expect(tabs.locator("[data-tab=inbox] .tab-n")).to_have_text("3")
                    expect(tabs.locator("[data-tab=today]")).to_have_attribute("aria-label", "Focus & Today")
                    for key, title in (("today", "Today"), ("next", "Next"), ("projects", "Projects"), ("inbox", "Inbox")):
                        tabs.locator(f"[data-tab={key}]").tap()
                        expect(tp.locator("#list-name")).to_have_text(title)
                        expect(tabs.locator(f"[data-tab={key}]")).to_have_attribute("aria-current", "page")
                        expect(tabs.locator("[aria-current=page]")).to_have_count(1)
                    expect(tp.locator(".row .t", has_text=f"ph-in0 {tag}")).to_have_count(1)
                    tabs.locator("[data-tab=projects]").tap()
                    tp.locator(".pcard", has_text=f"PH proj {tag}").tap()  # a project's screen keeps Projects lit
                    expect(tp.locator("#list-name")).to_have_text(f"PH proj {tag}")
                    expect(tabs.locator("[data-tab=projects]")).to_have_attribute("aria-current", "page")
                    # Lists: a screen with the kept lists and everything the menu holds (area switch, Weekly review, Settings)
                    tabs.locator("[data-tab=lists]").tap()
                    expect(tp.locator("#list-name")).to_have_text("Lists")
                    scr = tp.locator("#items .lists-screen")
                    expect(scr).to_be_visible()
                    for q in ("#lists-areas", "[data-act=settings]", "[data-act=search]", "[data-act=trash]"):
                        expect(scr.locator(q)).to_be_visible()
                    expect(tabs.locator("[data-tab=lists]")).to_have_attribute("aria-current", "page")
                    expect(tabs.locator("[aria-current=page]")).to_have_count(1)
                    # Waiting and Someday are tabs of Next
                    tabs.locator("[data-tab=next]").tap()
                    tp.locator(".ntab[data-ntab=someday]").tap()
                    expect(tp.locator("#list-name")).to_have_text("Next")
                    expect(tp.locator("[data-group=someday] .row .t", has_text=f"ph-some {tag}")).to_have_count(1)
                    expect(tabs.locator("[data-tab=next]")).to_have_attribute("aria-current", "page")
                    # Weekly review from the avatar menu
                    tp.locator("#settings-btn").tap()
                    dl = tp.locator("#dlg-lists")
                    expect(dl).to_be_visible()
                    dl.locator("[data-act=review]").tap()
                    expect(tp.locator("#dlg-review")).to_be_visible()
                    tp.locator("#dlg-review .rv-x").first.tap()
                    expect(tp.locator("#dlg-review")).not_to_be_visible()
                    # The bar stays with the field focused (no on-screen keyboard here); adding works from any tab
                    tabs.locator("[data-tab=next]").tap()
                    tp.locator("#add-input").tap()
                    expect(tabs).to_be_visible()
                    tp.locator("#add-input").fill(f"ph-added {tag}")
                    tp.locator("#add-input").press("Enter")
                    added = wait_for(lambda: cl_srv(f"ph-added {tag}"), what="added from the Next actions tab")
                    assert added["list_id"] == ph["inbox"], added
                    api.c.delete(f"/api/items/{added['id']}").raise_for_status()  # keep the Inbox to the three for Clarify
                    tp.evaluate("document.activeElement.blur()")
                    expect(tabs).to_be_visible()
                    for scheme in ("light", "dark"):
                        tp.emulate_media(color_scheme=scheme)
                        tp.wait_for_timeout(300)
                        tp.locator(".dock").screenshot(path=f"web/tests/screenshots/phone-tabs-{scheme}.png")
                finally:
                    tctx.close()
                page.set_viewport_size({"width": 1280, "height": 800})
                try:
                    expect(page.locator("#tabs")).to_be_hidden()  # the sidebar instead
                    expect(page.locator("#side")).to_be_visible()
                finally:
                    page.set_viewport_size({"width": 390, "height": 844})

            check("phone: bottom bar tabs open Inbox, Today, Next, Projects, Lists; Next has Waiting and Someday tabs; hidden on desktop", ph_tabs)

            def ph_clarify():
                tctx = ph_ctx()
                try:
                    tp = ph_page(tctx)
                    tp.locator("#tabs [data-tab=inbox]").tap()
                    tp.locator("[data-act=clarify]").tap()
                    dlg = tp.locator("#dlg-clarify")
                    expect(dlg).to_be_visible()
                    card = dlg.locator(".cl-item .cl-t")
                    expect(card).to_have_text(f"ph-in0 {tag}")
                    for b in dlg.locator(".cl-opt").all() + dlg.locator(".cl-actions .btn").all():
                        bb = b.bounding_box()
                        assert bb["height"] >= 48 and bb["width"] >= 120, bb
                    dlg.locator(".cl-opt[data-kind=now]").tap()
                    expect(dlg.locator(".cl-opt.sel[data-kind=now]")).to_be_visible()
                    dlg.locator("[data-act=cl-confirm]").tap()
                    wait_for(lambda: cl_srv(f"ph-in0 {tag}")["done"], what="Do it now by tap")
                    expect(card).to_have_text(f"ph-in1 {tag}")
                    dlg.locator("[data-act=cl-skip]").tap()
                    expect(card).to_have_text(f"ph-in2 {tag}")
                    dlg.locator(".cl-opt[data-kind=task]").tap()
                    tp.set_viewport_size({"width": 390, "height": 420})  # the on-screen keyboard takes half the screen
                    dlg.locator("#cl-text").tap()
                    dlg.locator("#cl-text").fill(f"ph-task {tag}")
                    for q in ("#cl-text", "[data-act=cl-confirm]"):
                        expect(dlg.locator(q)).to_be_in_viewport()
                    dlg.locator("[data-state=waiting]").scroll_into_view_if_needed()
                    dlg.locator("[data-state=waiting]").tap()
                    expect(dlg.locator("[data-state=waiting]")).to_have_attribute("aria-pressed", "true")
                    dlg.locator("[data-act=cl-confirm]").tap()
                    t = wait_for(lambda: cl_srv(f"ph-task {tag}"), what="task by tap")
                    assert (t["list_id"], t["state"]) == (ph["tasks"], "waiting"), t
                    tp.set_viewport_size({"width": 390, "height": 844})
                    expect(card).to_have_text(f"ph-in1 {tag}")  # the skipped one comes last
                    dlg.locator(".cl-opt[data-kind=trash]").tap()
                    dlg.locator("[data-act=cl-confirm]").tap()
                    expect(dlg).not_to_be_visible()
                    wait_for(lambda: (cl_srv(f"ph-in1 {tag}") or {"deleted": True})["deleted"], what="trash by tap")
                    expect(tp.locator("#tabs [data-tab=inbox] .tab-n")).to_have_count(0)  # Inbox zero: no count
                finally:
                    tctx.close()

            check("phone: Clarify by tap, big buttons, field and chips usable with the keyboard open", ph_clarify)

            def pwa_scopes():
                from urllib.parse import urljoin, urlsplit
                scopes = {}
                for name in ("todo", "calendar"):
                    url = f"{root}{name}/manifest.webmanifest"
                    m = httpx.get(url).json()
                    scope = urlsplit(urljoin(url, m["scope"])).path
                    assert urlsplit(urljoin(url, m["start_url"])).path.startswith(scope), (name, m["start_url"])
                    assert urlsplit(urljoin(url, m["id"])).path == scope, (name, m["id"], scope)
                    scopes[name] = scope
                assert scopes == {"todo": "/todo/", "calendar": "/calendar/"}, scopes
                for x in scopes.values():
                    for y in scopes.values():
                        assert x == y or not x.startswith(y), f"nested scopes: {scopes}"
                r = httpx.get(root + "?list=L1&item=I1", follow_redirects=False)
                assert r.status_code in (301, 302, 307, 308), r.status_code
                assert urlsplit(r.headers["location"]).path == "/todo/" and urlsplit(r.headers["location"]).query == "list=L1&item=I1", r.headers["location"]
                sw = httpx.get(root + "sw.js").text  # old root worker is replaced by the kill switch
                assert "unregister" in sw and "todo-shell-" in sw

            check("PWAs: two sibling scopes, / redirects to /todo/ keeping the query", pwa_scopes)

            def calendar_outlook_new_event():
                # An ICS feed with "New events: Outlook": picking it opens Outlook on the web with the event filled in.
                # Needs TODO_ALLOW_PRIVATE_FETCH=1 on the server: the feed is served from 127.0.0.1. The real Outlook is never loaded.
                import http.server
                import threading
                from urllib.parse import parse_qs, urlsplit

                class Feed(http.server.BaseHTTPRequestHandler):
                    def do_GET(self):  # noqa: N802
                        body = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//e2e//EN\r\nEND:VCALENDAR\r\n"
                        self.send_response(200)
                        self.send_header("Content-Type", "text/calendar")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *a):
                        pass

                srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Feed)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                u, pw = (a.user2, a.password2) if a.user2 else (a.user, a.password)
                cal_api = Api(a.base, u, pw)
                cid = str(uuid.uuid4())
                cal_api.c.post("/api/cal/sync", json={"since": 0, "pull": False, "changes": [
                    {"entity": "calendar", "id": cid, "ts": int(time.time() * 1000), "fields": {"name": f"Mine {tag}", "color": "#059669"}}]}).raise_for_status()
                r = cal_api.c.post("/api/cal/sources", json={"kind": "ics", "url": f"http://127.0.0.1:{srv.server_address[1]}/f.ics", "name": f"Feed {tag}"})
                assert r.status_code == 200, f"{r.status_code} {r.text} (start the server with TODO_ALLOW_PRIVATE_FETCH=1)"
                src = r.json()
                assert src["create_in"] is None
                ctx5 = fast(p.chromium.launch(headless=not a.headed).new_context(viewport={"width": 390, "height": 844}))
                hits = []

                def fake_outlook(route):  # never load the real Outlook
                    hits.append(route.request.url)
                    route.fulfill(status=200, content_type="text/html", body="<p>fake outlook</p>")

                ctx5.route("https://outlook.office.com/**", fake_outlook)
                try:
                    pl = ctx5.new_page()
                    login(pl, base, u, pw)
                    pl.goto(root + "calendar/")
                    pl.wait_for_function("(id) => window.__cal && [...__cal.S.cals.values()].some((c) => c.source_id === id)", arg=src["id"], timeout=15000)
                    # Settings > Sources: the choice is there, Off is pressed; Outlook turns it on.
                    pl.evaluate("__cal.openSettings('accounts')")
                    grp = pl.locator(f"#dlg-settings [aria-labelledby='new-{src['id']}']")
                    expect(grp.locator("button[aria-pressed=true]")).to_have_text("Off")
                    grp.get_by_role("button", name="Outlook").click()
                    expect(grp.locator("button[aria-pressed=true]")).to_have_text("Outlook")
                    pl.wait_for_function("(id) => [...__cal.S.cals.values()].some((c) => c.source_id === id && c.create_in === 'outlook')", arg=src["id"], timeout=15000)
                    pl.evaluate("document.querySelectorAll('dialog[open]').forEach(d => d.close())")
                    # New event: the Outlook calendar is offered but not the default.
                    pl.evaluate("__cal.openEdit({})")
                    pills = pl.locator("#dlg-edit .sc-picks").first
                    expect(pills.locator("button", has_text=f"Feed {tag} (Outlook)")).to_have_count(1)
                    expect(pills.locator("button[aria-pressed=true]")).to_have_text(f"Mine {tag}")
                    expect(pl.locator("#dlg-edit .sh-go")).to_have_text("Save")
                    pl.fill("#dlg-edit input[name=title]", "Čšž & a+b #1")
                    pl.fill("#dlg-edit input[name=sd]", "2026-12-22")
                    pl.fill("#dlg-edit input[name=stime]", "09:00")
                    pl.fill("#dlg-edit input[name=etime]", "10:00")
                    pl.fill("#dlg-edit input[name=location]", "A&B")
                    pills.locator("button", has_text="(Outlook)").click()
                    expect(pl.locator("#dlg-edit .sh-go")).to_have_text("Open in Outlook")
                    expect(pl.locator("#dlg-edit select[name=reminder]")).to_be_hidden()
                    expect(pl.locator("#dlg-edit select[name=via]")).to_be_hidden()
                    pills.locator("button", has_text=f"Mine {tag}").click()  # switching back restores everything
                    expect(pl.locator("#dlg-edit .sh-go")).to_have_text("Save")
                    expect(pl.locator("#dlg-edit select[name=reminder]")).to_be_visible()
                    pills.locator("button", has_text="(Outlook)").click()
                    pl.click("#dlg-edit .sh-go")
                    expect(pl.locator("#dlg-edit")).not_to_be_visible()
                    expect(pl.locator("#toast")).to_contain_text("Finish in Outlook")
                    wait_for(lambda: hits, what="Outlook opened")
                    q = urlsplit(hits[0])
                    assert q.path == "/calendar/0/deeplink/compose", hits[0]
                    qs = parse_qs(q.query)
                    assert qs["subject"] == ["Čšž & a+b #1"] and qs["location"] == ["A&B"] and qs["allday"] == ["false"], hits[0]
                    assert qs["startdt"] == ["2026-12-22T09:00:00"] and qs["enddt"] == ["2026-12-22T10:00:00"], hits[0]
                    assert "+" not in q.query and "%20" in q.query, hits[0]
                    # Nothing was saved here, and the Outlook calendar is now the one picked first.
                    assert pl.evaluate("[...__cal.S.events.values()].filter(e => e.title.startsWith('Čšž')).length") == 0
                    pl.evaluate("__cal.openEdit({})")
                    expect(pl.locator("#dlg-edit .sc-picks").first.locator("button[aria-pressed=true]")).to_contain_text("(Outlook)")
                    # Enter in the title does the same as the button; end before start is refused first.
                    pl.fill("#dlg-edit input[name=title]", "Second")
                    pl.fill("#dlg-edit input[name=sd]", "2026-12-23")
                    pl.fill("#dlg-edit input[name=ed]", "2026-12-22")
                    pl.press("#dlg-edit input[name=title]", "Enter")
                    expect(pl.locator("#dlg-edit [role=alert]")).to_contain_text("ends before it starts")
                    assert len(hits) == 1, hits
                    pl.fill("#dlg-edit input[name=ed]", "2026-12-23")
                    pl.press("#dlg-edit input[name=title]", "Enter")
                    wait_for(lambda: pl.wait_for_timeout(50) or len(hits) == 2, what="second Outlook tab")
                    assert "subject=Second" in hits[1], hits[1]
                    # Quick add goes the same way.
                    pl.evaluate("__cal.openQuick()")
                    expect(pl.locator("#dlg-quick .sh-go")).to_have_text("Open in Outlook")
                    pl.fill("#dlg-quick input[name=quick]", "Dentist tomorrow 5pm")
                    pl.press("#dlg-quick input[name=quick]", "Enter")
                    wait_for(lambda: pl.wait_for_timeout(50) or len(hits) == 3, what="third Outlook tab")
                    assert "subject=Dentist&" in hits[2] and "T17:00:00" in hits[2], hits[2]
                    # Details of an event in the feed: read-only note and the Outlook link.
                    pl.evaluate("""() => { const c = [...__cal.S.cals.values()].find(c => c.create_in === 'outlook'); const d = new Date().toISOString().slice(0, 10);
                        const end = new Date(Date.now() + 864e5).toISOString().slice(0, 10);
                        __cal.S.events.set('x1', { id: 'x1', calendar_id: c.id, title: 'Feed event', all_day: true, start: d, end, tz: null, location: '', notes: '',
                          url: null, meeting_url: null, attendees: null, repeat: null, repeat_until: null, exdates: [], series_id: null, occurrence_start: null, deleted: false });
                        __cal.openEvent(__cal.instances(d, 1).find((x) => x.ev.id === 'x1')); }""")
                    link = pl.locator("#dlg-event .ro-note a")
                    expect(link).to_have_text("Open Outlook")
                    day = pl.evaluate("(() => { const d = new Date().toISOString().slice(0, 10); return d.split('-').map(Number).join('/'); })()")
                    url = f"https://outlook.office.com/calendar/view/day/{day}"
                    assert link.get_attribute("href") == url and "noopener" in link.get_attribute("rel")
                    pl.keyboard.press("o")
                    wait_for(lambda: pl.wait_for_timeout(50) or len(hits) == 4, what="o opens the day of the event")
                    assert hits[3] == url, hits[3]
                    pl.keyboard.press("Escape")
                    expect(pl.locator("#dlg-event")).not_to_be_visible()
                    pl.keyboard.press("o")
                    wait_for(lambda: pl.wait_for_timeout(50) or len(hits) == 5, what="o opens the shown day")
                    assert "/calendar/view/day/" in hits[4], hits[4]
                finally:
                    ctx5.close()
                    srv.shutdown()

            check("calendar: ICS feed with New events = Outlook opens Outlook with the event filled in", calendar_outlook_new_event)

            # ----- calendar: quick add picks the calendar; events move to other calendars -----
            def cal_env(label, *, many=0):
                """A user with two local calendars (Mine, Other), an ICS feed with one event and New events = Outlook, and a fake Outlook."""
                import datetime as dt
                import http.server
                import threading

                day2 = (dt.date.today() + dt.timedelta(days=2)).strftime("%Y%m%d")

                class Feed(http.server.BaseHTTPRequestHandler):
                    def do_GET(self):  # noqa: N802
                        body = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//e2e//EN\r\nBEGIN:VEVENT\r\nUID:feed1@e2e\r\n"
                                f"DTSTAMP:20260101T000000Z\r\nDTSTART:{day2}T100000Z\r\nDTEND:{day2}T110000Z\r\nSUMMARY:Feed meeting {label}\r\n"
                                "LOCATION:Room 4\r\nDESCRIPTION:Agenda\\nhttps://teams.microsoft.com/l/meetup-join/abc\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n").encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/calendar")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *a):
                        pass

                srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Feed)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                u, pw = (a.user2, a.password2) if a.user2 else (a.user, a.password)
                api = Api(a.base, u, pw)
                now = int(time.time() * 1000)
                env = {"u": u, "pw": pw, "api": api, "srv": srv, "hits": [], "day": dt.date.today() + dt.timedelta(days=2)}
                names = {"mine": f"Mine {label}", "other": f"Other {label}"}
                env["cal"] = {k: str(uuid.uuid4()) for k in names}
                changes = [{"entity": "calendar", "id": env["cal"][k], "ts": now + i, "fields": {"name": n, "color": ["#059669", "#db2777"][i]}}
                           for i, (k, n) in enumerate(names.items())]
                for i in range(many):
                    changes.append({"entity": "calendar", "id": str(uuid.uuid4()), "ts": now + 10 + i, "fields": {"name": f"Long calendar name {i} {label}", "color": "#2563eb"}})
                api.c.post("/api/cal/sync", json={"since": 0, "pull": False, "changes": changes}).raise_for_status()
                r = api.c.post("/api/cal/sources", json={"kind": "ics", "url": f"http://127.0.0.1:{srv.server_address[1]}/f.ics", "name": f"Feed {label}"})
                assert r.status_code == 200, f"{r.status_code} {r.text} (start the server with TODO_ALLOW_PRIVATE_FETCH=1)"
                env["src"] = r.json()
                api.c.patch(f"/api/cal/sources/{env['src']['id']}", json={"create_in": "outlook"}).raise_for_status()
                env["names"] = {**names, "feed": f"Feed {label}"}
                return env

            def cal_event(env, cal, title, **f):
                """Add an event through the API; returns its id."""
                eid = str(uuid.uuid4())
                day = env["day"].isoformat()
                fields = {"calendar_id": env["cal"][cal], "title": title, "all_day": False, "start": f"{day}T09:00:00Z", "end": f"{day}T10:00:00Z", "tz": "UTC", **f}
                r = env["api"].c.post("/api/cal/sync", json={"since": 0, "pull": False, "changes": [
                    {"entity": "event", "id": eid, "ts": int(time.time() * 1000), "fields": fields}]})
                r.raise_for_status()
                assert not r.json()["rejected"], r.json()["rejected"]
                return eid

            def cal_server_events(env):
                r = env["api"].c.post("/api/cal/sync", json={"since": 0, "pull": True, "changes": []})
                r.raise_for_status()
                return {e["id"]: e for e in r.json()["events"]}

            def cal_page(env, width=1440, height=900, mobile=False, scheme="light"):
                kw = {"has_touch": True, "is_mobile": True} if mobile else {}
                kw["color_scheme"] = scheme
                ctx = fast(p.chromium.launch(headless=not a.headed).new_context(viewport={"width": width, "height": height}, **kw))

                def fake_outlook(route):  # never load the real Outlook
                    env["hits"].append(route.request.url)
                    route.fulfill(status=200, content_type="text/html", body="<p>fake outlook</p>")

                ctx.route("https://outlook.office.com/**", fake_outlook)
                pl = ctx.new_page()
                login(pl, base, env["u"], env["pw"])
                pl.goto(root + "calendar/")
                pl.wait_for_function("(n) => window.__cal && [...__cal.S.cals.values()].some((c) => c.name === n) && [...__cal.S.events.values()].some((e) => e.title.startsWith('Feed meeting'))",
                                     arg=env["names"]["mine"], timeout=20000)
                pl.wait_for_function("() => navigator.serviceWorker.controller", timeout=15000)  # the worker may reload the page once when it takes over
                pl.wait_for_timeout(1500)
                return ctx, pl

            def cal_on(env, title):
                """Wait until the server has the event `title` (not deleted) and return it."""
                return wait_for(lambda: next((e for e in cal_server_events(env).values() if e["title"] == title and not e["deleted"]), None), what=f"event {title} on the server")

            def calendar_quick_pick():
                env = cal_env(f"qp {tag}", many=8)
                n = env["names"]
                ctx, pl = cal_page(env)
                try:
                    q = "#dlg-quick"
                    ids = pl.evaluate("[...__cal.S.cals.values()].filter(c => !c.deleted && (c.writable !== false || c.create_in === 'outlook')).map(c => c.id)")
                    pl.evaluate("__cal.openQuick()")
                    pills = pl.locator(f"{q} .sc-picks button")
                    expect(pills).to_have_count(len(ids))
                    expect(pl.locator(f"{q} .sc-picks [aria-pressed=true]")).to_have_count(1)
                    expect(pl.locator(f"{q} .qa-keys")).to_be_visible()  # the key is on screen on a laptop
                    inp = pl.locator(f"{q} input[name=quick]")
                    expect(inp).to_be_focused()
                    # mouse: a click picks, the preview follows, focus goes back to the text field, Enter adds there
                    inp.fill(f"Mouse pick {tag} tomorrow 14:00")
                    pills.filter(has_text=n["other"]).click()
                    expect(pills.filter(has_text=n["other"])).to_have_attribute("aria-pressed", "true")
                    expect(pl.locator(f"{q} .qa-prev")).to_contain_text(n["other"])
                    expect(inp).to_be_focused()
                    pl.keyboard.press("Enter")
                    expect(pl.locator(q)).not_to_be_visible()
                    assert cal_on(env, f"Mouse pick {tag}")["calendar_id"] == env["cal"]["other"]
                    # keyboard, without leaving the text field: Down / Up cycle, nothing is typed
                    pl.evaluate("__cal.openQuick()")
                    inp = pl.locator(f"{q} input[name=quick]")
                    inp.fill(f"Key pick {tag} tomorrow 15:00")
                    cur = pl.evaluate("[...document.querySelectorAll('#dlg-quick .sc-picks button')].findIndex(b => b.getAttribute('aria-pressed') === 'true')")
                    pl.keyboard.press("ArrowDown")
                    now = pl.evaluate("[...document.querySelectorAll('#dlg-quick .sc-picks button')].findIndex(b => b.getAttribute('aria-pressed') === 'true')")
                    assert now == (cur + 1) % len(ids), (cur, now)
                    pl.keyboard.press("ArrowUp")
                    pl.keyboard.press("ArrowUp")
                    now = pl.evaluate("[...document.querySelectorAll('#dlg-quick .sc-picks button')].findIndex(b => b.getAttribute('aria-pressed') === 'true')")
                    assert now == (cur - 1) % len(ids), (cur, now)
                    expect(inp).to_have_value(f"Key pick {tag} tomorrow 15:00")
                    expect(inp).to_be_focused()
                    for _ in range(len(ids)):  # walk to "Mine"
                        if n["mine"] in pl.locator(f"{q} .sc-picks [aria-pressed=true]").inner_text():
                            break
                        pl.keyboard.press("ArrowDown")
                    expect(pl.locator(f"{q} .sc-picks [aria-pressed=true]")).to_contain_text(n["mine"])
                    pl.keyboard.press("Enter")
                    expect(pl.locator(q)).not_to_be_visible()
                    assert cal_on(env, f"Key pick {tag}")["calendar_id"] == env["cal"]["mine"]
                    # Tab goes on to the pills; arrows or h / l move, Enter picks
                    pl.evaluate("__cal.openQuick()")
                    inp = pl.locator(f"{q} input[name=quick]")
                    inp.fill(f"Tab pick {tag} tomorrow 16:00")
                    inp.press("Tab")
                    expect(pl.locator(f"{q} .sc-picks button").first).to_be_focused()
                    pl.keyboard.press("ArrowRight")
                    pl.keyboard.press("l")
                    pl.keyboard.press("h")
                    focused = pl.evaluate("[...document.querySelectorAll('#dlg-quick .sc-picks button')].indexOf(document.activeElement)")
                    assert focused == 1, focused
                    pl.keyboard.press("Enter")
                    expect(pl.locator(f"{q} .sc-picks button").nth(1)).to_have_attribute("aria-pressed", "true")
                    expect(pl.locator(f"{q} .sc-picks button").nth(1)).to_be_focused()  # a key press keeps the focus where it is
                    # the Outlook calendar: the button and the preview say so
                    pl.locator(f"{q} .sc-picks button", has_text=n["feed"]).click()
                    expect(pl.locator(f"{q} .sh-go")).to_have_text("Open in Outlook")
                    expect(pl.locator(f"{q} .qa-prev")).to_contain_text("(Outlook)")
                    # More takes the picked calendar to the editor
                    pl.locator(f"{q} .sc-picks button", has_text=n["other"]).click()
                    expect(pl.locator(f"{q} .sh-go")).to_have_text("Add")
                    pl.click(f"{q} .sh-done")
                    expect(pl.locator("#dlg-edit .sc-picks[aria-label=Calendar] [aria-pressed=true]")).to_contain_text(n["other"])
                    expect(pl.locator("#dlg-edit input[name=title]")).to_have_value(f"Tab pick {tag}")
                    pl.keyboard.press("Escape")
                    # the keys are in the help
                    pl.keyboard.press("?")
                    expect(pl.locator("#dlg-keys")).to_contain_text("previous / next calendar")
                    pl.keyboard.press("Escape")
                    # one calendar only: no pills
                    pl.evaluate("""() => { const all = [...__cal.S.cals.values()].filter(c => c.writable !== false); all.slice(1).forEach(c => { c.deleted = true; });
                        [...__cal.S.cals.values()].filter(c => c.create_in === 'outlook').forEach(c => { c.deleted = true; }); __cal.openQuick(); }""")
                    expect(pl.locator(f"{q} input[name=quick]")).to_be_visible()
                    expect(pl.locator(f"{q} .sc-picks")).to_have_count(0)
                    expect(pl.locator(f"{q} .qa-keys")).to_have_count(0)
                finally:
                    ctx.close()
                # phone, 390 px, many calendars, keyboard open
                ctx, pl = cal_page(env, 390, 844, mobile=True)
                try:
                    pl.evaluate("__cal.openQuick()")
                    expect(pl.locator(f"{q} .sc-picks")).to_be_visible()
                    expect(pl.locator(f"{q} .qa-keys")).to_be_hidden()  # no hardware keys on a phone
                    pl.set_viewport_size({"width": 390, "height": 420})  # the on-screen keyboard takes half the screen
                    pl.fill(f"{q} input[name=quick]", f"Phone pick {tag} tomorrow 11:00")
                    box = pl.locator(f"{q} .qa-cals").bounding_box()
                    assert box["x"] >= 0 and box["x"] + box["width"] <= 390 + 1, box
                    assert pl.evaluate("document.documentElement.scrollWidth") <= 390
                    pk = pl.locator(f"{q} .sc-picks")
                    assert pk.evaluate("e => e.scrollWidth > e.clientWidth"), "many calendars scroll sideways"
                    assert pk.evaluate("e => e.getBoundingClientRect().height") < 90
                    for sel in (f"{q} input[name=quick]", f"{q} .sc-picks", f"{q} .sh-go"):
                        expect(pl.locator(sel)).to_be_in_viewport()
                    b = pl.locator(f"{q} .sc-picks button", has_text=n["other"])
                    b.scroll_into_view_if_needed()
                    b.tap()
                    expect(b).to_have_attribute("aria-pressed", "true")
                    expect(pl.locator(f"{q} .qa-prev")).to_contain_text(n["other"])
                    pl.locator(f"{q} .sh-go").tap()
                    assert cal_on(env, f"Phone pick {tag}")["calendar_id"] == env["cal"]["other"]
                finally:
                    ctx.close()
                    env["srv"].shutdown()

            check("calendar: quick add picks the calendar by mouse and keys, also on 390 px", calendar_quick_pick)

            def calendar_move_event():
                env = cal_env(f"mv {tag}")
                n, cal = env["names"], env["cal"]
                ctx, pl = cal_page(env)
                try:
                    def edit_event(title):
                        pl.evaluate("""(t) => { const ev = [...__cal.S.events.values()].find((e) => e.title === t && !e.deleted);
                            __cal.openEdit({ inst: __cal.instances(ev.start.slice(0, 10), 2).find((x) => x.ev.id === ev.id) }); }""", title)
                        expect(pl.locator("#dlg-edit")).to_be_visible()
                        return pl.locator("#dlg-edit .sc-picks").first

                    def has(eid):  # a new page load syncs: the event made through the API shows up
                        safe_reload(pl)
                        pl.wait_for_function("(id) => window.__cal && __cal.S.events.has(id)", arg=eid, timeout=15000)

                    # local to local: still the plain change of calendar
                    e1 = cal_event(env, "mine", f"Local move {tag}")
                    has(e1)
                    pills = edit_event(f"Local move {tag}")
                    expect(pills.locator("[aria-pressed=true]")).to_contain_text(n["mine"])
                    expect(pills.locator("button", has_text=n["feed"])).to_have_count(1)  # every calendar is a target now
                    pills.locator("button", has_text=n["other"]).click()
                    pl.click("#dlg-edit .sh-go")
                    expect(pl.locator("#dlg-edit")).not_to_be_visible()
                    wait_for(lambda: cal_server_events(env)[e1]["calendar_id"] == cal["other"] and e1, what="local move")
                    assert [e for e in cal_server_events(env).values() if e["title"] == f"Local move {tag}" and not e["deleted"]][0]["move_from"] is None

                    # to Outlook: "Open in Outlook", then the question; Esc keeps the event
                    e2 = cal_event(env, "mine", f"Outlook keep {tag}")
                    has(e2)
                    pills = edit_event(f"Outlook keep {tag}")
                    pills.locator("button", has_text=n["feed"]).click()
                    expect(pl.locator("#dlg-edit .sh-go")).to_have_text("Open in Outlook")
                    pl.click("#dlg-edit .sh-go")
                    wait_for(lambda: pl.wait_for_timeout(50) or env["hits"], what="Outlook opened")
                    assert f"subject=Outlook%20keep%20{tag.replace(' ', '%20')}" in env["hits"][-1], env["hits"][-1]
                    ask = pl.locator("#dlg-delete")
                    expect(ask).to_be_visible()
                    expect(ask).to_contain_text("Did you save it in Outlook?")
                    expect(ask.get_by_role("button", name="Keep it here")).to_be_focused()
                    pl.keyboard.press("Escape")
                    expect(ask).not_to_be_visible()
                    assert not cal_server_events(env)[e2]["deleted"] and cal_server_events(env)[e2]["calendar_id"] == cal["mine"]
                    # Yes deletes it here
                    e3 = cal_event(env, "mine", f"Outlook yes {tag}")
                    has(e3)
                    edit_event(f"Outlook yes {tag}").locator("button", has_text=n["feed"]).click()
                    pl.click("#dlg-edit .sh-go")
                    expect(ask).to_be_visible()
                    ask.get_by_role("button", name="Yes, delete it here").click()
                    wait_for(lambda: cal_server_events(env)[e3]["deleted"], what="deleted after Yes")

                    # a repeating event keeps the plain moves and says why
                    e4 = cal_event(env, "mine", f"Repeating {tag}", repeat="d:1")
                    has(e4)
                    pills = edit_event(f"Repeating {tag}")
                    expect(pills.locator("button", has_text=n["feed"])).to_have_count(0)
                    expect(pills.locator("button", has_text=n["other"])).to_have_count(1)
                    expect(pl.locator("#dlg-edit")).to_contain_text("Repeating events can't move to another account")
                    pl.keyboard.press("Escape")

                    # a Google calendar and a CalDAV one that exist in this browser only: the change that is sent
                    sent = []

                    def fake_sync(route):
                        sent.append(route.request.post_data_json)
                        route.fulfill(status=200, content_type="application/json", body=json.dumps(
                            {"cursor": 1, "rejected": [], "calendars": [], "events": [], "users": []}))

                    e5 = cal_event(env, "mine", f"To Google {tag}", location="Room 4", reminder=30)
                    has(e5)
                    pl.evaluate("""async () => { const { tx } = await import('/calendar/db.js');
                        for (const [id, kind, name] of [['g-fake', 'google', 'Gcal fake'], ['d-fake', 'caldav', 'Dav fake']]) {
                          const c = { id, name, color: '#ea580c', kind, source_id: 's-' + id, writable: true, owner: __cal.S.user.id, members: [__cal.S.user.id], deleted: false, hidden: false, my_color: null, rev: 1 };
                          await tx(['calendars'], 'readwrite', async (s) => { s.calendars.put(c); }); __cal.S.cals.set(id, c); } }""")
                    pl.evaluate("""(id) => { const e = __cal.S.events.get(id); e.meeting_url = 'https://meet.example.com/xyz'; e.notes = 'Agenda'; }""", e5)
                    pl.route("**/api/cal/sync", fake_sync)
                    pills = edit_event(f"To Google {tag}")
                    pills.locator("button", has_text="Gcal fake").click()
                    expect(pl.locator("#dlg-edit .sh-go")).to_have_text("Save")
                    expect(pl.locator("#dlg-edit select[name=reminder]")).to_have_value("30")
                    pl.click("#dlg-edit .sh-go")
                    expect(pl.locator("#dlg-edit")).not_to_be_visible()
                    wait_for(lambda: pl.wait_for_timeout(50) or any(c["fields"].get("move_from") for s in sent for c in s["changes"]), what="the move was sent")
                    ch = next(c for s in sent for c in s["changes"] if c["fields"].get("move_from"))
                    f = ch["fields"]
                    assert f["move_from"] == e5 and f["calendar_id"] == "g-fake" and f["title"] == f"To Google {tag}", f
                    assert f["location"] == "Room 4" and f["reminder"] == 30 and f["tz"] and f["start"].endswith("T09:00:00Z"), f
                    assert "https://meet.example.com/xyz" in f["notes"] and f["notes"].startswith("Agenda"), f  # the link is kept in the notes
                    assert not any(c["id"] == e5 for s in sent for c in s["changes"]), "the original is not touched by the client"
                    # while the copy is on its way the original is not shown twice; when the push failed, it shows again
                    shown = lambda: pl.evaluate("([t, d]) => __cal.instances(d, 3).filter((x) => x.ev.title === t).map((x) => x.ev.id)", [f"To Google {tag}", env["day"].isoformat()])
                    assert shown() == [ch["id"]], shown()
                    pl.evaluate("(id) => { __cal.S.events.get(id).sync_error = 'Move not finished, the original is kept.'; __cal.render(); }", ch["id"])
                    assert sorted(shown()) == sorted([e5, ch["id"]]), shown()
                    pl.unroute("**/api/cal/sync")
                finally:
                    ctx.close()
                    env["srv"].shutdown()

            check("calendar: an event moves to another calendar, also to Outlook (asks first)", calendar_move_event)

            def calendar_copy_from_feed():
                env = cal_env(f"cp {tag}")
                n = env["names"]
                ctx, pl = cal_page(env)
                try:
                    pl.evaluate("""(t) => { const ev = [...__cal.S.events.values()].find((e) => e.title === t);
                        __cal.openEvent(__cal.instances(ev.start.slice(0, 10), 3).find((x) => x.ev.id === ev.id)); }""", f"Feed meeting cp {tag}")
                    expect(pl.locator("#dlg-event .ro-note")).to_contain_text("Read-only")
                    expect(pl.locator("#dlg-event .sheet-acts [data-act=copy]")).to_have_text("Copy to calendar…")
                    pl.click("#dlg-event [data-act=copy]")
                    expect(pl.locator("#dlg-event")).not_to_be_visible()
                    ed = pl.locator("#dlg-edit")
                    expect(ed).to_be_visible()
                    expect(ed.locator("input[name=title]")).to_have_value(f"Feed meeting cp {tag}")
                    expect(ed.locator("input[name=location]")).to_have_value("Room 4")
                    assert "https://teams.microsoft.com/l/meetup-join/abc" in ed.locator("textarea[name=notes]").input_value()
                    expect(ed.locator("input[name=sd]")).to_have_value(env["day"].isoformat())
                    expect(ed.locator("input[name=stime]")).to_have_value(pl.evaluate("(d) => { const t = new Date(d + 'T10:00:00Z'); return String(t.getHours()).padStart(2, '0') + ':' + String(t.getMinutes()).padStart(2, '0'); }", env["day"].isoformat()))
                    pressed = ed.locator(".sc-picks[aria-label=Calendar] [aria-pressed=true]")
                    expect(pressed).to_have_count(1)
                    expect(pressed).not_to_contain_text(f"Feed cp {tag}")  # never the source
                    ed.locator(".sc-picks button", has_text=n["other"]).click()
                    pl.click("#dlg-edit .sh-go")
                    expect(ed).not_to_be_visible()
                    cp = wait_for(lambda: next((e for e in cal_server_events(env).values() if e["title"] == f"Feed meeting cp {tag}" and e["calendar_id"] == env["cal"]["other"]), None), what="copy on the server")
                    assert "meetup-join" in cp["notes"] and cp["location"] == "Room 4", cp
                    assert any(e["title"] == f"Feed meeting cp {tag}" and e["calendar_id"] != env["cal"]["other"] and not e["deleted"] for e in cal_server_events(env).values()), "the feed event stays"
                finally:
                    ctx.close()
                    env["srv"].shutdown()

            check("calendar: a read-only feed event is copied to another calendar", calendar_copy_from_feed)

            def close_all(pl):
                """Close the open sheets the way a user does (Esc, one by one): each one gives its history entry back."""
                for _ in range(4):
                    if not pl.locator("dialog[open]").count():
                        return
                    pl.keyboard.press("Escape")
                    pl.wait_for_timeout(250)

            def calendar_move_shots():
                shots = os.environ.get("GTD_SHOTS")
                if not shots:
                    return
                os.makedirs(shots, exist_ok=True)
                env = cal_env(f"sh {tag}", many=8)
                cal_event(env, "mine", f"Dentist {tag}", location="Room 4", notes="Bring the card")
                cal_event(env, "mine", f"Standup {tag}", repeat="d:1")
                try:
                    for name, (w, hgt, mobile, scheme) in {"laptop": (1440, 900, False, "light"), "phone": (390, 844, True, "light"), "laptop-dark": (1440, 900, False, "dark")}.items():
                        ctx, pl = cal_page(env, w, hgt, mobile, scheme)
                        try:
                            shot = lambda key: pl.screenshot(path=os.path.join(shots, f"move-{key}-{name}.png"))
                            pl.evaluate("__cal.openQuick()")
                            pl.fill("#dlg-quick input[name=quick]", "Dentist friday 14:00")
                            pl.wait_for_timeout(300)
                            shot("quick")
                            if mobile:
                                pl.set_viewport_size({"width": 390, "height": 420})
                                pl.wait_for_timeout(300)
                                shot("quick-keyboard")
                                pl.set_viewport_size({"width": 390, "height": 844})
                            close_all(pl)
                            for title, key in ((f"Dentist {tag}", "edit"), (f"Standup {tag}", "edit-repeating")):
                                pl.evaluate("""(t) => { const ev = [...__cal.S.events.values()].find((e) => e.title === t && !e.deleted);
                                    __cal.openEdit({ inst: __cal.instances(ev.start.slice(0, 10), 2).find((x) => x.ev.id === ev.id) }); }""", title)
                                pl.wait_for_timeout(400)
                                shot(key)
                                if key == "edit":
                                    pl.locator("#dlg-edit .sc-picks").first.locator("button", has_text=env["names"]["feed"]).click()
                                    pl.click("#dlg-edit .sh-go")
                                    expect(pl.locator("#dlg-delete")).to_be_visible()
                                    pl.wait_for_timeout(400)
                                    shot("outlook-question")
                                    pl.keyboard.press("Escape")
                                close_all(pl)
                            pl.evaluate("""(t) => { const ev = [...__cal.S.events.values()].find((e) => e.title.startsWith(t));
                                __cal.openEvent(__cal.instances(ev.start.slice(0, 10), 3).find((x) => x.ev.id === ev.id)); }""", "Feed meeting")
                            pl.wait_for_timeout(400)
                            shot("readonly-copy")
                        finally:
                            ctx.close()
                finally:
                    env["srv"].shutdown()

            check("calendar: screenshots of quick add, edit targets, the Outlook question and Copy (GTD_SHOTS)", calendar_move_shots)





        except Exception as e:  # noqa: BLE001
            if not RESULTS or RESULTS[-1][1]:  # not a failed check, which was already printed
                import traceback
                traceback.print_exc()
                RESULTS.append(("(code between checks)", False, repr(e)))
        finally:
            ctx.close()

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed, total {sum(t for _, t in TIMES):.1f} s")
    print("slowest: " + "; ".join(f"{n} ({t:.1f} s)" for n, t in sorted(TIMES, key=lambda x: -x[1])[:5]))
    if SKIPPED:
        print(f"skipped {len(SKIPPED)} checks (--only)")
    for n, ok, msg in failed:
        print(f"FAILED  {n}: {msg}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
