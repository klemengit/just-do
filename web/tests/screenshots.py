"""Phone-size screenshots of the PWA in light and dark mode, with seeded demo data.

    uv run --with playwright --with httpx python web/tests/screenshots.py --user demo --password pw

Seeding is idempotent (fixed IDs). Output: web/tests/screenshots/*.png
"""

import argparse
import datetime as dt
import time
import uuid
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

OUT = Path(__file__).parent / "screenshots"
NS = uuid.UUID("7d8f5a52-31a5-4c43-9f43-8f0c2b9a0a11")


def uid(name):
    return str(uuid.uuid5(NS, name))


def seed(base, user, password):
    c = httpx.Client(base_url=base, timeout=10)
    tok = c.post("/api/login", json={"username": user, "password": password, "device": "shots"}).json()["token"]
    c.headers["Authorization"] = f"Bearer {tok}"
    now = int(time.time() * 1000)
    day = lambda n: (dt.date.today() + dt.timedelta(days=n)).isoformat()  # noqa: E731
    ch = []

    def lst(key, name, kind, pos):
        ch.append({"entity": "list", "id": uid(key), "ts": now, "fields": {"name": name, "kind": kind, "position": pos}})

    def item(key, lkey, text, n, **f):
        ch.append({"entity": "item", "id": uid(key), "ts": now - 100000 + n * 1000,
                   "fields": {"list_id": uid(lkey), "text": text, "position": now - 100000 + n * 1000,
                              "deleted": False, **f}})

    lst("groceries", "Groceries", "shopping", 1)
    lst("home", "Home", "tasks", 2)
    lst("weekend", "Weekend trip", "tasks", 3)
    g = [("Milk 2l", "Hofer"), ("Free-range eggs", "Hofer"), ("Sourdough bread", "Lidl"), ("Bananas", "Lidl"),
         ("Greek yoghurt", "Lidl"), ("Toothpaste", "dm"), ("Sunscreen SPF 50", "dm"), ("Batteries AA", None),
         ("Basil plant", None), ("Pasta", "Spar"), ("Tomato sauce", "Spar"), ("Parmesan", "Spar"), ("Olives", "Spar")]
    for n, (t, s) in enumerate(g):
        item(f"g{n}", "groceries", t, n, store=s, done=False, done_at=None)
    for n, (t, s) in enumerate([("Coffee beans", "Hofer"), ("Olive oil", "Lidl"), ("Dish soap", "dm")]):
        item(f"gd{n}", "groceries", t, 20 + n, store=s, done=True, done_at=now - n * 600000)
    tasks = [("Call the plumber", day(0), "Kitchen sink drips again"), ("Pay electricity bill", day(-1), ""),
             ("Book dentist appointment", day(3), ""), ("Return library books", day(1), ""),
             ("Fix bike brakes", None, "Rear pads, size check first"), ("Water the balcony plants", None, "")]
    def at(days, hour):
        d = (dt.datetime.now() + dt.timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
        return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    reminders = {0: at(1, 9), 2: at(3, 9), 3: at(0, 23)}
    for n, (t, d, notes) in enumerate(tasks):
        item(f"t{n}", "home", t, n, due=d, notes=notes, done=False, done_at=None, remind_at=reminders.get(n))
    for n, t in enumerate(["Change bed sheets", "Take out recycling"]):
        item(f"td{n}", "home", t, 20 + n, done=True, done_at=now - n * 900000)
    r = c.post("/api/sync", json={"since": 0, "pull": False, "changes": ch})
    r.raise_for_status()
    assert not r.json()["rejected"], r.json()["rejected"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    a = ap.parse_args()
    base = a.base.rstrip("/") + "/todo/"
    seed(a.base, a.user, a.password)
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as p:
        b = p.chromium.launch()
        for scheme in ("light", "dark"):
            ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                color_scheme=scheme, is_mobile=True, has_touch=True)
            pg = ctx.new_page()
            pg.goto(base)
            pg.wait_for_selector("#login:not([hidden])")
            pg.wait_for_timeout(700)
            pg.screenshot(path=OUT / f"{scheme}-login.png")
            pg.fill("#login-form input[name=username]", a.user)
            pg.fill("#login-form input[name=password]", a.password)
            pg.click("#login-form button[type=submit]")
            pg.wait_for_selector("#app:not([hidden])")

            def open_list(name):
                pg.click("#settings-btn")
                pg.locator("#dlg-lists .menu-li", has=pg.locator(".name", has_text=name)).first.locator(".menu-btn").click()
                pg.wait_for_timeout(500)
                pg.locator("#add-input").blur()

            open_list("Home")
            pg.screenshot(path=OUT / f"{scheme}-tasks.png")
            pg.locator(".row", has=pg.locator(".t", has_text="Return library books")).locator("[data-act=edit]").click()
            pg.wait_for_timeout(500)
            pg.screenshot(path=OUT / f"{scheme}-edit-task.png")
            pg.click("#dlg-edit [data-chip=remind]")
            pg.wait_for_timeout(300)
            pg.screenshot(path=OUT / f"{scheme}-edit-picks.png")
            pg.keyboard.press("Escape")
            pg.wait_for_timeout(300)
            pg.click("#add-input")
            pg.fill("#add-input", "Book train tickets")
            pg.locator("#chips [data-task=tomorrow]").click()
            pg.locator("#chips [data-task=remind]").click()
            pg.locator("#chips [data-remind=tomorrow]").click()
            pg.wait_for_timeout(400)
            pg.screenshot(path=OUT / f"{scheme}-typing-tasks.png")
            pg.fill("#add-input", "")
            pg.locator("#chips [data-task=tomorrow]").click()
            pg.locator("#chips [data-task=remind]").click()
            pg.locator("#chips [data-remind=clear]").click()
            pg.fill("#add-input", "Call mum tomorrow at 9")
            pg.wait_for_timeout(400)
            pg.screenshot(path=OUT / f"{scheme}-typing-date.png")
            pg.fill("#add-input", "")
            pg.locator("#add-input").blur()
            open_list("Groceries")
            pg.wait_for_timeout(300)
            pg.screenshot(path=OUT / f"{scheme}-shopping.png")
            pg.screenshot(path=OUT / f"{scheme}-switch.png")
            pg.click("#title-btn")
            pg.wait_for_timeout(300)
            pg.screenshot(path=OUT / f"{scheme}-title-menu.png")
            pg.mouse.click(380, 800)
            pg.fill("#add-input", "Tomatoes")
            pg.locator("#chips .chip[data-store=Lidl]").click()
            pg.wait_for_timeout(400)
            pg.screenshot(path=OUT / f"{scheme}-typing.png")
            pg.fill("#add-input", "")
            pg.locator("#chips .chip[data-store=Lidl]").click()
            pg.locator("#add-input").blur()
            pg.locator("#scroll").evaluate("e => e.scrollTop = 120")
            pg.wait_for_timeout(500)
            pg.screenshot(path=OUT / f"{scheme}-scrolled.png")
            pg.locator("#scroll").evaluate("e => e.scrollTop = 0")
            pg.click("[data-act=done-toggle]")
            pg.locator("#scroll").evaluate("e => e.scrollTop = e.scrollHeight")
            pg.wait_for_timeout(500)
            pg.screenshot(path=OUT / f"{scheme}-done.png")
            pg.click("#settings-btn")
            pg.wait_for_timeout(500)
            pg.screenshot(path=OUT / f"{scheme}-lists.png")
            pg.click("#dlg-lists [data-act=settings]")
            pg.wait_for_timeout(400)
            pg.screenshot(path=OUT / f"{scheme}-settings.png")
            pg.click("#dlg-lists [data-pref=pills] [data-v=false]")
            pg.click("#dlg-lists [data-pref=strip] [data-v=true]")
            pg.keyboard.press("Escape")
            pg.locator("#scroll").evaluate("e => e.scrollTop = 0")
            pg.wait_for_timeout(600)
            pg.screenshot(path=OUT / f"{scheme}-strip.png")
            ctx.close()
        b.close()
    print("\n".join(str(x) for x in sorted(OUT.glob("*.png"))))


if __name__ == "__main__":
    main()
