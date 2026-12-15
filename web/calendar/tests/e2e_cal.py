"""Playwright checks for the calendar PWA at a 390px phone width.

Run against a running server with two accounts ("ana" is used), for example:
    uv run --with playwright --with httpx python web/calendar/tests/e2e_cal.py \
        --base http://127.0.0.1:8791 --web-dir /path/to/served/web --user ana --password pw-ana --shots DIR
Screenshots use the built-in mock data (/calendar/?mock=1).
"""
import argparse
import os
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

PHONE = {"viewport": {"width": 390, "height": 844}, "has_touch": True, "is_mobile": True}
results = []


def check(name, fn):
    t0 = time.time()
    try:
        fn()
        results.append((name, True))
        print(f"PASS  {name}  ({time.time() - t0:.1f} s)")
    except Exception as e:  # noqa: BLE001
        results.append((name, False))
        print(f"FAIL  {name}: {" | ".join(str(e).splitlines()[:12]) if str(e) else repr(e)}")


def rect(page, sel):
    return page.eval_on_selector(sel, "e => { const r = e.getBoundingClientRect(); return {x: r.x, y: r.y, r: r.right, b: r.bottom, w: r.width, h: r.height}; }")


def overlap(a, b):
    return a["x"] < b["r"] and b["x"] < a["r"] and a["y"] < b["b"] and b["y"] < a["b"]


def set_pref(page, key, on):
    page.click("#me-btn")
    expect(page.locator("#dlg-settings")).to_be_visible()
    page.click("#dlg-settings [data-page=onehand]")  # settings are a list of subpages
    page.click(f"#dlg-settings [data-pref={key}] [data-v={'true' if on else 'false'}]")
    page.keyboard.press("Escape")  # back to the settings list
    expect(page.locator("#dlg-settings [data-page=onehand]")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#dlg-settings")).not_to_be_visible()


DESKTOP = {"viewport": {"width": 1280, "height": 800}, "timezone_id": "UTC"}
SYNC = """async (body) => {
  const r = await fetch('/api/cal/sync', {method: 'POST', headers: {'content-type': 'application/json',
    authorization: 'Bearer ' + __cal.S.token}, body: JSON.stringify(body)});
  return r.json();
}"""


def server_events(page):
    """Events as the server has them, by title."""
    res = page.evaluate(SYNC, {"since": 0, "pull": True, "changes": []})
    return {e["title"]: e for e in res["events"] if not e.get("deleted")}


def desktop_tests(p, a, out):
    """Laptop checks: arrows, and dragging in the week grid. Events are seeded through the sync API."""
    tag = uuid.uuid4().hex[:6]
    with tempfile.TemporaryDirectory() as profile:
        ctx = p.chromium.launch_persistent_context(profile, headless=True, **DESKTOP)
        ctx.set_default_timeout(5000)
        page = ctx.new_page()
        page.on("pageerror", lambda e: print("PAGEERROR", e))
        page.goto(a.base + "/calendar/")
        page.fill("#login-form input[name=username]", a.user)
        page.fill("#login-form input[name=password]", a.password)
        page.click("#login-form button[type=submit]")
        expect(page.locator("#app")).to_be_visible()
        expect(page.locator("#title")).not_to_have_text(" ")

        def arrows():
            page.evaluate("__cal.setView('week')")
            for sel in ("#prev", "#next"):
                expect(page.locator(sel)).to_be_visible()
            t, n, tod = rect(page, "#next"), rect(page, "#prev"), rect(page, "#today")
            assert abs((t["y"] + t["h"] / 2) - (tod["y"] + tod["h"] / 2)) < 12, (t, tod)
            assert not overlap(t, tod) and not overlap(n, tod)
            d0 = page.eval_on_selector(".panel.cur .tg-col", "e => e.dataset.date")
            page.click("#next")
            page.wait_for_timeout(500)
            d1 = page.eval_on_selector(".panel.cur .tg-col", "e => e.dataset.date")
            page.click("#prev")
            page.wait_for_timeout(500)
            d2 = page.eval_on_selector(".panel.cur .tg-col", "e => e.dataset.date")
            from datetime import date
            assert (date.fromisoformat(d1) - date.fromisoformat(d0)).days == 7 and d2 == d0, (d0, d1, d2)
            if out:
                out.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(out / "laptop_week_arrows.png"))
        check("laptop: arrows next to Today move one week", arrows)

        # fixtures: a monday of the shown week at 10:00, plus a daily repeating event and a read-only calendar
        from datetime import date, timedelta
        mon = date.fromisoformat(page.eval_on_selector(".panel.cur .tg-col", "e => e.dataset.date"))
        day = lambda i, hm: f"{(mon + timedelta(days=i)).isoformat()}T{hm}:00Z"  # noqa: E731
        cal, ts = str(uuid.uuid4()), int(time.time() * 1000)
        names = {k: f"{k} {tag}" for k in ("move", "size", "rep", "ro")}
        ev = lambda k, i, h1, h2, **kw: {"entity": "event", "id": str(uuid.uuid4()), "ts": ts, "fields": {  # noqa: E731
            "title": names[k], "all_day": False, "start": day(i, h1), "end": day(i, h2), "calendar_id": cal, "tz": "UTC",
            "location": "", "notes": "", "repeat": None, "repeat_until": None, "exdates": [], **kw}}
        res = page.evaluate(SYNC, {"since": 0, "pull": True, "changes": [
            {"entity": "calendar", "id": cal, "ts": ts, "fields": {"name": f"Drag {tag}", "color": "#0e7490"}},
            ev("move", 0, "10:00", "11:00"), ev("size", 1, "13:00", "14:00"),
            ev("rep", 0, "15:00", "16:00", repeat="d:1", repeat_until=(mon + timedelta(days=6)).isoformat()),
            ev("ro", 2, "10:00", "11:00")]})
        assert "events" in res, res
        page.reload()
        expect(page.locator("#title")).not_to_have_text(" ")
        page.evaluate("__cal.setView('week')")

        def box(sel):
            loc = page.locator(sel).first
            loc.scroll_into_view_if_needed()
            return loc.bounding_box()

        def evsel(k, nth=0):
            return f'.panel.cur .ev:has-text("{names[k]}")'

        def col_box(i):
            return page.locator(".panel.cur .tg-col").nth(i).bounding_box()

        def y_for(i, hm):
            h, m = map(int, hm.split(":"))
            return col_box(i)["y"] + (h + m / 60) * page.evaluate("__cal.S.H")

        def drag_to(x0, y0, x1, y1, shot=None, release=True):
            page.mouse.move(x0, y0)
            page.mouse.down()
            page.mouse.move((x0 + x1) / 2, (y0 + y1) / 2, steps=4)
            page.mouse.move(x1, y1, steps=4)
            if shot and out:
                page.screenshot(path=str(out / shot))
            if release:
                page.mouse.up()

        page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop = 8 * __cal.S.H")
        page.wait_for_timeout(200)

        def create_drag():
            c = col_box(3)
            y0 = y_for(3, "9:00") + 2
            drag_to(c["x"] + 20, y0, c["x"] + 20, y_for(3, "10:30") - 2, shot="laptop_week_drag_create.png")
            expect(page.locator("#dlg-edit")).to_be_visible()
            assert page.input_value("#dlg-edit input[type=time] >> nth=0") == "09:00"
            assert page.input_value("#dlg-edit input[type=time] >> nth=1") == "10:30"
            page.keyboard.press("Escape")
            expect(page.locator("#dlg-edit")).not_to_be_visible()
        check("laptop: drag on empty space prefills start and end", create_drag)

        def tap_create():
            c = col_box(4)
            page.mouse.click(c["x"] + 20, y_for(4, "9:00") + 2)
            expect(page.locator("#dlg-edit")).to_be_visible()
            assert page.input_value("#dlg-edit input[type=time] >> nth=0") == "09:00"
            assert page.input_value("#dlg-edit input[type=time] >> nth=1") == "10:00"
            page.keyboard.press("Escape")
            expect(page.locator("#dlg-edit")).not_to_be_visible()
        check("laptop: a plain click still opens a one-hour event", tap_create)

        def move():
            b = box(evsel("move"))
            assert page.eval_on_selector(evsel("move"), "e => getComputedStyle(e).cursor") == "grab"
            H = page.evaluate("__cal.S.H")
            c2 = col_box(2)
            drag_to(b["x"] + 10, b["y"] + 10, c2["x"] + 10, b["y"] + 10 + 2.5 * H, shot="laptop_week_drag_move.png", release=False)
            assert page.locator(".ghost").count() == 1, f"no ghost while moving {b} {c2} {page.evaluate('document.body.className')} {page.evaluate('__cal.S.H')}"
            page.mouse.up()
            expect(page.locator("#toast")).to_contain_text("Event moved")
            page.wait_for_timeout(800)
            e = server_events(page)[names["move"]]
            assert e["start"].startswith(day(2, "12:30")[:16]) and e["end"].startswith(day(2, "13:30")[:16]), e
        check("laptop: drag moves across columns, keeps duration", move)

        def undo_move():
            page.click("#toast button")
            page.wait_for_timeout(800)
            e = server_events(page)[names["move"]]
            assert e["start"].startswith(day(0, "10:00")[:16]) and e["end"].startswith(day(0, "11:00")[:16]), e
        check("laptop: Undo restores the moved event", undo_move)

        def esc_cancels():
            b = box(evsel("move"))
            drag_to(b["x"] + 10, b["y"] + 10, b["x"] + 10, b["y"] + 150, release=False)
            assert page.locator(".ghost").count() == 1
            page.keyboard.press("Escape")
            expect(page.locator(".ghost")).to_have_count(0)
            page.mouse.up()
            page.wait_for_timeout(500)
            assert server_events(page)[names["move"]]["start"].startswith(day(0, "10:00")[:16])
            assert not page.locator("#dlg-event").is_visible()
        check("laptop: Esc cancels a drag", esc_cancels)

        def resize():
            b = box(evsel("size"))
            H = page.evaluate("__cal.S.H")
            assert page.eval_on_selector(evsel("size") + " .ev-rs", "e => getComputedStyle(e).cursor") == "ns-resize"
            drag_to(b["x"] + b["width"] / 2, b["y"] + b["height"] - 3, b["x"] + b["width"] / 2, b["y"] + b["height"] - 3 + 0.5 * H)
            expect(page.locator("#toast")).to_contain_text("Event resized")
            page.wait_for_timeout(800)
            e = server_events(page)[names["size"]]
            assert e["start"].startswith(day(1, "13:00")[:16]) and e["end"].startswith(day(1, "14:30")[:16]), e
            page.click("#toast button")
            page.wait_for_timeout(800)
            assert server_events(page)[names["size"]]["end"].startswith(day(1, "14:00")[:16])
        check("laptop: dragging the bottom edge resizes; Undo restores", resize)

        def resize_min():
            b = box(evsel("size"))
            drag_to(b["x"] + b["width"] / 2, b["y"] + b["height"] - 3, b["x"] + b["width"] / 2, b["y"] - 100)
            page.wait_for_timeout(800)
            e = server_events(page)[names["size"]]
            assert e["start"].startswith(day(1, "13:00")[:16]) and e["end"].startswith(day(1, "13:15")[:16]), e
        check("laptop: resize keeps at least 15 minutes", resize_min)

        def hours_24():
            for sel in (".panel.cur .tg-body", ".panel.cur .ev"):
                txt = page.locator(sel).first.inner_text()
                assert not re.search(r"\b(AM|PM)\b", txt, re.I), (sel, txt)
            page.locator(evsel("size")).first.click()
            expect(page.locator("#dlg-event")).to_be_visible()
            assert not re.search(r"\b(AM|PM)\b", page.inner_text("#dlg-event"), re.I)
            assert re.search(r"13:00 . 13:15", page.inner_text("#dlg-event")), page.inner_text("#dlg-event")
            page.keyboard.press("Escape")
            expect(page.locator("#dlg-event")).not_to_be_visible()
        check("week grid, chips and details use 24-hour times", hours_24)

        def read_only():
            page.evaluate("(id) => { __cal.S.cals.get(id).writable = false; __cal.render(); }", cal)
            for k in names:
                assert page.locator(f'{evsel(k)}.dr').count() == 0, "handle on " + k
                assert page.locator(f'{evsel(k)} .ev-rs').count() == 0, "resize handle on " + k
            b = box(evsel("ro"))
            drag_to(b["x"] + 10, b["y"] + 10, b["x"] + 10, b["y"] + 120)
            assert page.locator(".ghost").count() == 0, "ghost on read-only"
            page.wait_for_timeout(300)
            assert server_events(page)[names["ro"]]["start"].startswith(day(2, "10:00")[:16])
            b = box(evsel("ro"))
            page.mouse.click(b["x"] + 10, b["y"] + 10)
            expect(page.locator("#dlg-event")).to_be_visible()
            page.keyboard.press("Escape")
            page.evaluate("(id) => { __cal.S.cals.get(id).writable = true; __cal.render(); }", cal)
        check("read-only calendar: no drag handle, tap still opens details", read_only)

        def remote_writable():
            page.evaluate("""() => {
                __cal.S.cals.set('g-e2e', { id: 'g-e2e', kind: 'google', name: 'Google e2e', writable: true, color: '#0b8043' });
                __cal.S.cals.set('i-e2e', { id: 'i-e2e', kind: 'ics', name: 'ICS e2e', writable: false, color: '#64748b' });
                __cal.openEdit({});
            }""")
            picks = page.locator("#dlg-edit .sc-picks").first
            expect(picks).to_contain_text("Google e2e")
            assert "ICS e2e" not in picks.inner_text()
            picks.locator("button", has_text="Google e2e").click()
            expect(page.locator("#dlg-edit .ed-lbl", has_text="Repeat")).to_be_hidden()
            page.keyboard.press("Escape")
            page.evaluate("() => { __cal.S.cals.delete('g-e2e'); __cal.S.cals.delete('i-e2e'); __cal.render(); }")
        check("writable Google calendar in the picker, no repeat there", remote_writable)

        def repeating():
            first = page.locator(evsel("rep")).first
            b = first.bounding_box()
            H = page.evaluate("__cal.S.H")
            c1 = col_box(1)
            drag_to(b["x"] + 10, b["y"] + 10, c1["x"] + 10, b["y"] + 10 - H)  # next day, one hour earlier
            # a repeating event asks which events change; "All events" shifts the whole series
            expect(page.locator("#dlg-scope")).to_be_visible()
            page.click("#dlg-scope [data-scope=all]")
            expect(page.locator("#toast")).to_contain_text("Event moved")
            page.wait_for_timeout(800)
            e = server_events(page)[names["rep"]]
            assert e["start"].startswith(day(1, "14:00")[:16]) and e["end"].startswith(day(1, "15:00")[:16]), e
            assert e["repeat"] == "d:1"
            assert page.locator(f'.panel.cur .ev:has-text("{names["rep"]}")').count() >= 5
        check("repeating event: a move shifts the whole series", repeating)

        # ---- zoom (hour height): Ctrl + wheel, Ctrl+0, saved on this device ----
        HOUR_AT = """(y) => { const sc = document.querySelector('.panel.cur .tg-scroll'), b = sc.querySelector('.tg-body');
            return (sc.scrollTop + y - sc.getBoundingClientRect().top - b.offsetTop) / __cal.S.H; }"""
        page.keyboard.press("Escape")  # a failed check above may have left a sheet open
        page.reload()
        expect(page.locator("#title")).not_to_have_text(" ")
        page.evaluate("__cal.setView('week')")
        page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop = 6 * __cal.S.H")
        page.evaluate("localStorage.removeItem('cal-hour-h')")
        gc = col_box(3)
        px, py = gc["x"] + 30, 420

        def ctrl_wheel():
            page.evaluate("""() => { window.__wheelPrevented = []; addEventListener('wheel', (e) => { if (e.ctrlKey) __wheelPrevented.push(e.defaultPrevented); }); }""")
            h0 = page.evaluate("__cal.S.H")
            t0 = page.evaluate(HOUR_AT, py)
            page.mouse.move(px, py)
            page.keyboard.down("Control")
            for _ in range(4):
                page.mouse.wheel(0, -100)
                page.wait_for_timeout(30)
            page.keyboard.up("Control")
            h1 = page.evaluate("__cal.S.H")
            assert h1 > h0 * 1.4, (h0, h1)
            assert page.evaluate("getComputedStyle(document.querySelector('.panel.cur .tg')).getPropertyValue('--H')") == f"{h1}px"
            assert abs(page.evaluate(HOUR_AT, py) - t0) * h1 < 3, (t0, page.evaluate(HOUR_AT, py))
            assert page.evaluate("__wheelPrevented").count(False) == 0 and len(page.evaluate("__wheelPrevented")) == 4, "page zoom not prevented"
            if out:
                page.screenshot(path=str(out / "zoom_laptop_week.png"))
        check("zoom: Ctrl+wheel zooms the hour height, keeps the time under the pointer, no page zoom", ctrl_wheel)

        def wheel_plain():
            h0 = page.evaluate("__cal.S.H")
            top = page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop")
            page.mouse.wheel(0, 100)
            page.wait_for_timeout(100)
            assert page.evaluate("__cal.S.H") == h0
            assert page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop") != top
        check("zoom: a plain wheel still scrolls", wheel_plain)

        def zoom_saved():
            page.wait_for_timeout(300)
            h1 = page.evaluate("__cal.S.H")
            assert abs(float(page.evaluate("localStorage.getItem('cal-hour-h')")) - h1) < 0.1
            page.reload()
            expect(page.locator("#title")).not_to_have_text(" ")
            page.evaluate("__cal.setView('week')")
            assert abs(page.evaluate("__cal.S.H") - h1) < 0.1, (page.evaluate("__cal.S.H"), h1)
            assert page.evaluate("document.querySelector('.panel.cur .tg-col .ev') != null")
        check("zoom: the height survives a reload", zoom_saved)

        def drag_zoomed():
            page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop = 9 * __cal.S.H")
            page.wait_for_timeout(200)
            b = box(evsel("move"))
            H = page.evaluate("__cal.S.H")
            drag_to(b["x"] + 10, b["y"] + 10, b["x"] + 10, b["y"] + 10 + H)
            expect(page.locator("#toast")).to_contain_text("Event moved")
            page.wait_for_timeout(800)
            e = server_events(page)[names["move"]]
            assert e["start"].startswith(day(0, "11:00")[:16]), e
            page.click("#toast button")
            page.wait_for_timeout(800)
            assert server_events(page)[names["move"]]["start"].startswith(day(0, "10:00")[:16])
        check("zoom: an event drag still works at the zoomed height", drag_zoomed)

        def zoom_out_labels():
            c = col_box(3)
            page.mouse.move(c["x"] + 30, 400)
            page.keyboard.down("Control")
            for _ in range(30):
                page.mouse.wheel(0, 100)
            page.keyboard.up("Control")
            fit = page.evaluate("Math.max(20, (document.querySelector('.panel.cur .tg-scroll').clientHeight - 8) / 24)")
            assert abs(page.evaluate("__cal.S.H") - fit) < 0.1, (page.evaluate("__cal.S.H"), fit)
            boxes = page.eval_on_selector_all(".panel.cur .tg-hours span", "els => els.filter(e => e.offsetParent).map(e => { const r = e.getBoundingClientRect(); return [r.top, r.bottom]; })")
            assert 6 <= len(boxes) <= 12, len(boxes)
            assert all(boxes[i][1] <= boxes[i + 1][0] for i in range(len(boxes) - 1)), boxes
            assert page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollHeight <= document.querySelector('.panel.cur .tg-scroll').clientHeight + 90"), "whole day not visible"
            ev = page.locator(evsel("move")).first.bounding_box()
            assert ev["height"] >= 16, ev
        check("zoom: fully zoomed out the 24 hours fill the grid and the labels thin out", zoom_out_labels)

        def ctrl0():
            page.keyboard.down("Control")
            page.keyboard.press("0")
            page.keyboard.up("Control")
            page.wait_for_timeout(100)
            assert page.evaluate("__cal.S.zoom") is None
            assert page.evaluate("localStorage.getItem('cal-hour-h')") is None
            assert 36 <= page.evaluate("__cal.S.H") <= 64
        check("zoom: Ctrl+0 over the grid resets to the default", ctrl0)

        # clean up fixtures
        page.evaluate(SYNC, {"since": 0, "pull": False, "changes": [
            {"entity": "calendar", "id": cal, "ts": ts + 10**6, "fields": {"deleted": True}}]})
        ctx.close()


def touch_drag(page, cdp, x, y0, dy, steps=8):
    """Finger down at (x, y0), move down by dy, lift."""
    pt = lambda yy: [{"x": x, "y": yy}]
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pt(y0)})
    for i in range(1, steps + 1):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": pt(y0 + dy * i / steps)})
        page.wait_for_timeout(16)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def pinch(page, cdp, cx, cy, d0, d1, steps=10, end=True):
    """Two fingers on a vertical line around (cx, cy), moving from distance d0 to d1 apart."""
    pts = lambda d: [{"x": cx, "y": cy - d / 2, "id": 1}, {"x": cx, "y": cy + d / 2, "id": 2}]  # noqa: E731
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pts(d0)})
    for i in range(1, steps + 1):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": pts(d0 + (d1 - d0) * i / steps)})
        page.wait_for_timeout(16)
    if end:
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def phone_zoom_tests(p, a, out):
    """Phone: pinch zoom of the week grid with two touch points (CDP touch events)."""
    with tempfile.TemporaryDirectory() as profile:
        ctx = p.chromium.launch_persistent_context(profile, headless=True, **PHONE)
        ctx.set_default_timeout(5000)
        page = ctx.new_page()
        page.goto(a.base + "/calendar/")
        page.fill("#login-form input[name=username]", a.user)
        page.fill("#login-form input[name=password]", a.password)
        page.click("#login-form button[type=submit]")
        expect(page.locator("#app")).to_be_visible()
        expect(page.locator("#title")).not_to_have_text(" ")
        page.evaluate("__cal.setView('week')")
        cdp = ctx.new_cdp_session(page)
        HOUR_AT = """(y) => { const sc = document.querySelector('.panel.cur .tg-scroll'), b = sc.querySelector('.tg-body');
            return (sc.scrollTop + y - sc.getBoundingClientRect().top - b.offsetTop) / __cal.S.H; }"""
        page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop = 8 * __cal.S.H")
        page.wait_for_timeout(200)
        cy = 450

        def pinch_out():
            h0, t0 = page.evaluate("__cal.S.H"), page.evaluate(HOUR_AT, cy)
            pinch(page, cdp, 200, cy, 80, 240)
            page.wait_for_timeout(100)
            h1 = page.evaluate("__cal.S.H")
            assert h1 > h0 * 2, (h0, h1)
            assert abs(page.evaluate(HOUR_AT, cy) - t0) * h1 < 4, (t0, page.evaluate(HOUR_AT, cy), h1)
            assert page.evaluate("document.documentElement.scrollTop") == 0 and page.evaluate("visualViewport.scale") == 1
            assert abs(float(page.evaluate("localStorage.getItem('cal-hour-h')")) - h1) < 0.1
            if out:
                page.screenshot(path=str(out / "zoom_phone_check_in.png"))
        check("zoom: phone pinch out zooms in and keeps the time under the fingers", pinch_out)

        def pinch_in():
            h0, t0 = page.evaluate("__cal.S.H"), page.evaluate(HOUR_AT, cy)
            pinch(page, cdp, 200, cy, 240, 60)
            h1 = page.evaluate("__cal.S.H")
            assert h1 < h0 * 0.6, (h0, h1)
            assert abs(page.evaluate(HOUR_AT, cy) - t0) * h1 < 4 or page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop") == 0
        check("zoom: phone pinch in zooms out", pinch_in)

        def no_swipe_no_edit():
            d0 = page.eval_on_selector(".panel.cur .tg-col", "e => e.dataset.date")
            pinch(page, cdp, 200, cy, 100, 160)
            page.wait_for_timeout(500)
            assert page.eval_on_selector(".panel.cur .tg-col", "e => e.dataset.date") == d0
            assert not page.locator("#dlg-edit").is_visible()
        check("zoom: a pinch does not swipe the period or open a new event", no_swipe_no_edit)

        def fits_and_clamps():
            pinch(page, cdp, 200, cy, 300, 20)
            sc = ".panel.cur .tg-scroll"
            gap = page.evaluate("""() => { const sc = document.querySelector('.panel.cur .tg-scroll'), b = sc.querySelector('.tg-body');
                return sc.getBoundingClientRect().bottom - (b.getBoundingClientRect().top + 24 * __cal.S.H); }""")
            assert abs(gap) < 2, gap  # the day ends at the bottom of the grid: no empty area
            if out:
                page.screenshot(path=str(out / "zoom_phone_out_check.png"))
            page.evaluate("localStorage.setItem('cal-hour-h', '20'); __cal.S.zoom = 20; __cal.render()")
            page.wait_for_timeout(200)
            assert page.evaluate("__cal.S.H") > 20.5 and abs(float(page.evaluate("localStorage.getItem('cal-hour-h')")) - page.evaluate("__cal.S.H")) < 0.1
            page.set_viewport_size({"width": 844, "height": 390})  # rotation: a lower grid needs a lower fit height
            page.wait_for_timeout(500)
            fit = page.evaluate("Math.max(20, (document.querySelector('.panel.cur .tg-scroll').clientHeight - 8) / 24)")
            assert page.evaluate("__cal.S.H") >= fit - 0.1
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(500)
        check("zoom: zoomed out to the limit the day fills the grid; a saved low height is raised", fits_and_clamps)

        def hold_cancelled():
            page.wait_for_timeout(300)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": 150, "y": cy, "id": 1}]})
            page.wait_for_timeout(150)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": 150, "y": cy, "id": 1}, {"x": 250, "y": cy, "id": 2}]})
            page.wait_for_timeout(600)
            assert page.locator(".ghost").count() == 0 and not page.evaluate("document.body.classList.contains('gdragging')")
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        check("zoom: a second finger cancels a pending long-press", hold_cancelled)

        def one_finger_scroll():
            pinch(page, cdp, 200, cy, 60, 260)  # zoom in so there is something to scroll
            page.wait_for_timeout(300)
            top = page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop")
            touch_drag(page, cdp, 200, 600, -250)
            page.wait_for_timeout(200)
            assert page.evaluate("document.querySelector('.panel.cur .tg-scroll').scrollTop") > top + 50
        check("zoom: one-finger scroll still works afterwards", one_finger_scroll)

        def two_tap_reset():
            def tap2():
                two = [{"x": 150, "y": cy, "id": 1}, {"x": 250, "y": cy, "id": 2}]
                cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": two})
                page.wait_for_timeout(40)
                cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            tap2()
            page.wait_for_timeout(120)
            assert page.evaluate("__cal.S.zoom") is not None
            tap2()
            page.wait_for_timeout(150)
            assert page.evaluate("__cal.S.zoom") is None and page.evaluate("localStorage.getItem('cal-hour-h')") is None
            assert 36 <= page.evaluate("__cal.S.H") <= 64
        check("zoom: a two-finger double tap resets to the default", two_tap_reset)
        ctx.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--user2")  # accepted so the todo e2e wrapper script can run this file
    ap.add_argument("--password2")
    ap.add_argument("--web-dir", default=os.environ.get("TODO_WEB_DIR") or str(Path(__file__).resolve().parent.parent.parent),
                    help="web directory the server serves; the Update app check edits calendar/sw.js in it "
                         "(default: $TODO_WEB_DIR, else this repo's web/)")
    ap.add_argument("--shots", default="", help="directory for phone screenshots (skipped if empty)")
    a = ap.parse_args()
    tag = uuid.uuid4().hex[:6]
    title = f"E2E {tag}"

    with sync_playwright() as p, tempfile.TemporaryDirectory() as profile:
        ctx = p.chromium.launch_persistent_context(profile, headless=True, **PHONE)
        ctx.set_default_timeout(5000)
        page = ctx.new_page()

        def login():
            page.goto(a.base + "/calendar/")
            page.fill("#login-form input[name=username]", a.user)
            page.fill("#login-form input[name=password]", a.password)
            page.click("#login-form button[type=submit]")
            expect(page.locator("#app")).to_be_visible()
            expect(page.locator("#title")).not_to_have_text(" ")
        check("login", login)

        def default_layout():
            bar, vb = rect(page, ".bar"), rect(page, "#view-btn")
            assert page.evaluate("getComputedStyle(document.querySelector('#views')).display") == "none"
            assert vb["y"] >= bar["y"] and vb["b"] <= bar["b"] + 0.5 and bar["y"] < 100, (bar, vb)
            assert not page.evaluate("document.documentElement.classList.contains('bottom-bar')")
        check("default: controls on top", default_layout)

        def menu_open(up):
            page.click("#view-btn")
            expect(page.locator("#dlg-views")).to_be_visible()
            vb, m = rect(page, "#view-btn"), rect(page, "#dlg-views .sheet-body")
            assert (m["b"] <= vb["y"] + 1) if up else (m["y"] >= vb["b"] - 1), (up, vb, m)
            assert m["x"] >= 0 and m["r"] <= 390 and m["y"] >= 0 and m["b"] <= 844, m

        def view_menu_down():
            menu_open(False)
            items = page.locator("#dlg-views [data-view]")
            assert items.count() == 5
            assert page.locator("#dlg-views [aria-checked=true]").count() == 1
            page.click("#dlg-views [data-view=week]")
            expect(page.locator("#dlg-views")).not_to_be_visible()
            expect(page.locator("#view-name")).to_have_text("Week")
            assert page.locator(".panel.cur .tg-col").count() == 7
        check("phone view menu: drops down, picks Week", view_menu_down)

        def view_menu_close():
            url = page.url
            menu_open(False)
            page.keyboard.press("Escape")
            expect(page.locator("#dlg-views")).not_to_be_visible()
            menu_open(False)
            page.mouse.click(30, 500)
            expect(page.locator("#dlg-views")).not_to_be_visible()
            menu_open(False)
            page.go_back()
            expect(page.locator("#dlg-views")).not_to_be_visible()
            assert page.url == url and page.locator("#app").is_visible()
            expect(page.locator("#view-name")).to_have_text("Week")
        check("phone view menu: Esc, outside tap and back close only the menu", view_menu_close)

        def pull_down():
            cdp = ctx.new_cdp_session(page)
            # view menu: long pull closes, short pull snaps back
            menu_open(False)
            page.wait_for_timeout(500)  # let the open animation finish before measuring
            m = rect(page, "#dlg-views .sheet-body")
            touch_drag(page, cdp, m["x"] + 20, m["y"] + 20, 25)
            page.wait_for_timeout(400)
            assert page.locator("#dlg-views").is_visible()
            assert abs(rect(page, "#dlg-views .sheet-body")["y"] - m["y"]) < 2
            touch_drag(page, cdp, m["x"] + 20, m["y"] + 20, 150)
            expect(page.locator("#dlg-views")).not_to_be_visible()
            # settings sheet: short pull stays, long pull closes
            page.click("#me-btn")
            expect(page.locator("#dlg-settings")).to_be_visible()
            page.wait_for_timeout(500)
            g = rect(page, "#dlg-settings .grab")
            touch_drag(page, cdp, 195, g["y"] + 2, 30)
            page.wait_for_timeout(400)
            assert page.locator("#dlg-settings").is_visible()
            touch_drag(page, cdp, 195, g["y"] + 2, 200)
            expect(page.locator("#dlg-settings")).not_to_be_visible()
            assert page.locator("#app").is_visible()
        check("pull down closes the view menu and a sheet; a short pull snaps back", pull_down)

        def back_to_agenda():
            page.click("#view-btn")
            page.click("#dlg-views [data-view=agenda]")
            expect(page.locator("#view-name")).to_have_text("Agenda")
        check("phone view menu: back to Agenda", back_to_agenda)

        def bottom_on():
            set_pref(page, "bottomBar", True)
            assert page.evaluate("document.documentElement.classList.contains('bottom-bar')")
            bar, fab, vp = rect(page, ".bar"), rect(page, "#fab"), rect(page, "#vp")
            assert bar["y"] > 844 / 2, bar
            assert bar["b"] <= 844 + 0.5 and bar["b"] > 844 - 40, bar
            assert not overlap(fab, bar), (fab, bar)
            assert fab["b"] <= bar["y"], (fab, bar)
            assert vp["b"] <= bar["y"] + 0.5 and vp["y"] < 20, vp
            assert fab["x"] > 390 / 2, fab
        check("controls at the bottom: layout, no overlap", bottom_on)

        def view_menu_up():
            menu_open(True)
            page.click("#dlg-views [data-view=week]")
            expect(page.locator("#view-name")).to_have_text("Week")
            page.click("#view-btn")
            page.click("#dlg-views [data-view=agenda]")
            expect(page.locator("#view-name")).to_have_text("Agenda")
        check("phone view menu: opens upward with the bottom bar", view_menu_up)

        def fab_left():
            set_pref(page, "fabLeft", True)
            fab = rect(page, "#fab")
            assert fab["r"] < 390 / 2 and fab["x"] >= 8, fab
            bar = rect(page, ".bar")
            assert not overlap(fab, bar)
        check("+ button on the left", fab_left)

        def persists():
            page.reload()
            expect(page.locator("#title")).not_to_have_text(" ")
            html = page.evaluate("[...document.documentElement.classList]")
            assert "bottom-bar" in html and "fab-left" in html, html
            page.click("#me-btn")
            page.click("#dlg-settings [data-page=onehand]")
            for k in ("bottomBar", "fabLeft"):
                expect(page.locator(f"#dlg-settings [data-pref={k}] [data-v=true]")).to_have_attribute("aria-pressed", "true")
            page.keyboard.press("Escape")
            page.keyboard.press("Escape")
            expect(page.locator("#dlg-settings")).not_to_be_visible()
        check("both settings persist after reload", persists)

        def tap_targets():
            for sel in ("#view-btn", "#today", "#me-btn", "#menu-btn", "#fab"):
                r = rect(page, sel)
                assert r["h"] >= 40 and r["w"] >= 40 or sel in ("#today", "#view-btn"), (sel, r)
                assert r["h"] >= 40, (sel, r)
        check("tap targets at least 40px tall", tap_targets)

        def create_event():
            page.click("#fab")  # opens the text quick-add; no date in the text = next full hour today
            expect(page.locator("#dlg-quick")).to_be_visible()
            page.fill("#dlg-quick input.ttl", title)
            page.click("#dlg-quick .sh-go")
            expect(page.locator("#dlg-quick")).not_to_be_visible()
            expect(page.locator(".ag-row", has_text=title).first).to_be_visible()
        check("create event", create_event)

        def agenda_24h():
            txt = page.inner_text("#vp")
            assert not re.search(r"\b(AM|PM)\b", txt, re.I), txt[:300]
            assert re.search(r"\b\d\d:\d\d\b", txt), txt[:300]
            r = page.locator(".ag-row", has_text=title).first
            assert r.locator(".ag-time > span").first.bounding_box()["height"] < 24, "time wraps onto two lines"
        check("agenda uses 24-hour times on one line", agenda_24h)

        def toast_clear():
            page.evaluate("document.querySelector('#toast').hidden = false")
            t, fab = rect(page, "#toast"), rect(page, "#fab")
            assert not overlap(t, fab) or fab["x"] + fab["w"] < t["x"], (t, fab)
            assert t["b"] <= rect(page, ".bar")["y"], t
            page.evaluate("document.querySelector('#toast').hidden = true")
        check("toast sits above the controls", toast_clear)

        def back_closes_one_layer():
            url = page.url
            page.click("#menu-btn")
            expect(page.locator("#dlg-cals")).to_be_visible()
            page.evaluate("window.__cal.openEdit({})")
            expect(page.locator("#dlg-edit")).to_be_visible()
            page.go_back()
            expect(page.locator("#dlg-edit")).not_to_be_visible()
            expect(page.locator("#dlg-cals")).to_be_visible()
            page.go_back()
            expect(page.locator("#dlg-cals")).not_to_be_visible()
            assert page.url == url
        check("back gesture closes one layer at a time", back_closes_one_layer)

        def backdrop_and_esc():
            page.click(".panel.cur .ag-row >> nth=0")  # not the inert neighbour panels
            expect(page.locator("#dlg-event")).to_be_visible()
            page.keyboard.press("Escape")
            expect(page.locator("#dlg-event")).not_to_be_visible()
            page.click(".panel.cur .ag-row >> nth=0")  # not the inert neighbour panels
            expect(page.locator("#dlg-event")).to_be_visible()
            page.mouse.click(195, 20)  # backdrop above the sheet
            expect(page.locator("#dlg-event")).not_to_be_visible()
        check("Esc and backdrop tap close the sheet", backdrop_and_esc)

        def delete_undo():
            row = page.locator(".ag-row", has_text=title).first
            row.click()
            page.click("#dlg-event .btn:has-text('Delete')")
            expect(page.locator("#toast")).to_contain_text("Event deleted")
            expect(page.locator(".ag-row", has_text=title)).to_have_count(0)
            page.click("#toast button")
            expect(page.locator(".ag-row", has_text=title).first).to_be_visible()
        check("delete event, Undo restores it", delete_undo)

        def long_toast_one_line():
            # The calendar toasts carry no user text today; feed the toast a 300-character line to pin the CSS.
            page.evaluate("""() => { const t = document.querySelector('#toast'); t.replaceChildren();
              const s = document.createElement('span'); s.textContent = 'Left "' + 'x'.repeat(300) + '"';
              const b = document.createElement('button'); b.textContent = 'Undo'; t.append(s, b); t.hidden = false; }""")
            b, ub = rect(page, "#toast"), rect(page, "#toast button")
            vw = page.viewport_size["width"]
            assert b["h"] < 60, b
            assert ub["x"] >= 0 and ub["x"] + ub["w"] <= vw, (ub, vw)
            page.evaluate("document.querySelector('#toast').hidden = true")
        check("toast: a 300-character line stays on one line, Undo in view", long_toast_one_line)

        def cleanup():
            page.locator(".ag-row", has_text=title).first.click()
            page.click("#dlg-event .btn:has-text('Delete')")
            expect(page.locator(".ag-row", has_text=title)).to_have_count(0)
        check("cleanup", cleanup)

        def update_app():
            sw_file = Path(a.web_dir).expanduser() / "calendar" / "sw.js"
            orig = sw_file.read_text()
            try:
                page.goto(a.base + "/calendar/")
                page.wait_for_function("navigator.serviceWorker.controller !== null", timeout=15000)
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
                page.click("#me-btn")
                page.click("#dlg-settings [data-page=app]")
                sw_file.write_text(orig.replace("const VERSION = '", "const VERSION = '9.9.9-test-", 1))
                with page.expect_navigation(timeout=20000):
                    page.click("#dlg-settings [data-act=reload-app]")
                log = page.evaluate("JSON.parse(sessionStorage.getItem('uplog'))")
                assert any(re.fullmatch(r"Downloading \d+/\d+", t) for t in log), f"no progress shown: {log}"
                assert "zz-marker" in page.evaluate("caches.keys()"), "caches were wiped"
                page.click("#me-btn")
                page.click("#dlg-settings [data-page=app]")
                expect(page.locator("#app-version")).to_have_text(re.compile(r"9\.9\.9-test-"), timeout=5000)
            finally:
                sw_file.write_text(orig)
        check("Update app: progress, one reload, new version shown, caches kept", update_app)
        ctx.close()

        desktop_tests(p, a, Path(a.shots) if a.shots else None)
        phone_zoom_tests(p, a, Path(a.shots) if a.shots else None)

        if a.shots:
            out = Path(a.shots)
            out.mkdir(parents=True, exist_ok=True)
            for scheme in ("light", "dark"):
                for bottom in (False, True):
                    c = p.chromium.launch().new_context(color_scheme=scheme, **PHONE)
                    c.set_default_timeout(5000)
                    c.add_init_script(
                        "localStorage.setItem('cal-prefs', JSON.stringify(%s))"
                        % ("{bottomBar:true,fabLeft:true}" if bottom else "{}"))
                    pg = c.new_page()
                    pg.goto(a.base + "/calendar/?mock=1")
                    expect(pg.locator("#title")).not_to_have_text(" ")
                    for view in ("agenda", "week", "month"):
                        pg.click("#view-btn")
                        pg.click(f"#dlg-views [data-view={view}]")
                        pg.wait_for_timeout(500)
                        pg.screenshot(path=str(out / f"{view}_{'bottom' if bottom else 'top'}_{scheme}.png"))
                        if view == "week":
                            pg.click("#view-btn")
                            pg.wait_for_timeout(400)
                            pg.screenshot(path=str(out / f"week_menu_{'bottom' if bottom else 'top'}_{scheme}.png"))
                            pg.keyboard.press("Escape")
                    if bottom:
                        pg.click("#me-btn")
                        pg.wait_for_timeout(500)
                        pg.screenshot(path=str(out / f"settings_bottom_{scheme}.png"))
                    c.browser.close()

    failed = [n for n, ok in results if not ok]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
