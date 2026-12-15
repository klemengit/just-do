"""End-to-end test of the public listener: waiting-for-approval sign-in, the admin app, devices.

Needs a server with two listeners and a fresh database whose first user is an admin::

    T=$(mktemp -d); cd server
    uv run python -c "from todo_server import db; p='$T/t.db'; db.init_db(p); c=db.connect(p); \
db.add_user(c,'ana','pw-ana',None); db.add_user(c,'bor','pw-bor',None); db.set_admin(c,1,True); c.commit()"
    TODO_DB=$T/t.db TODO_PORT=8793 TODO_PUBLIC_PORT=8794 TODO_WEB_DIR=$PWD/../web uv run todo-server &

    uv run --with playwright --with httpx python web/tests/e2e_public.py \
        --base http://127.0.0.1:8793 --public http://127.0.0.1:8794 \
        --user ana --password pw-ana --user2 bor --password2 pw-bor [--shots DIR]
"""

import argparse
import re
import sys
import time
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

RESULTS = []
T = 12000  # ms; the page polls every 3 s


def check(name, fn):
    t0 = time.time()
    try:
        fn()
        RESULTS.append((name, True))
        print(f"PASS  {name}  ({time.time() - t0:.1f} s)")
    except Exception as e:  # noqa: BLE001
        RESULTS.append((name, False))
        print(f"FAIL  {name}: {type(e).__name__}: {str(e)[:600]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="tailnet listener")
    ap.add_argument("--public", required=True, help="public listener")
    ap.add_argument("--user", required=True, help="an admin")
    ap.add_argument("--password", required=True)
    ap.add_argument("--user2", required=True, help="not an admin")
    ap.add_argument("--password2", required=True)
    ap.add_argument("--shots")
    a = ap.parse_args()
    tail, pub = a.base.rstrip("/"), a.public.rstrip("/")
    shots = Path(a.shots) if a.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    expect.set_options(timeout=T)

    admin_tok = httpx.post(f"{tail}/api/login", json={"username": a.user, "password": a.password, "device": "setup"}).json()["token"]
    ah = {"Authorization": f"Bearer {admin_tok}"}
    # Keep the weekly review from opening over the pages.
    for u, pw in ((a.user, a.password), (a.user2, a.password2)):
        t = httpx.post(f"{tail}/api/login", json={"username": u, "password": pw, "device": "setup"}).json()["token"]
        httpx.patch(f"{tail}/api/me", json={"review_enabled": False}, headers={"Authorization": f"Bearer {t}"}).raise_for_status()

    def approve_via_api(label_part=None):
        rows = httpx.get(f"{tail}/api/admin/pending", headers=ah).json()
        for p in rows:
            httpx.post(f"{tail}/api/admin/pending/{p['id']}/approve", headers=ah).raise_for_status()
        return rows

    with sync_playwright() as p:
        browser = p.chromium.launch()
        phone = browser.new_context(viewport={"width": 390, "height": 844})
        desk = browser.new_context(viewport={"width": 1280, "height": 800})
        page = phone.new_page()
        adm = desk.new_page()

        def fill_login(pg, root, user, pw):
            pg.goto(root)
            pg.fill("#login-form input[name=username]", user)
            pg.fill("#login-form input[name=password]", pw)
            pg.click("#login-form button[type=submit]")

        # ---- the admin app ----
        def admin_not_admin():
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            pg = ctx.new_page()
            fill_login(pg, tail + "/admin/", a.user2, a.password2)
            expect(pg.locator("#login-error")).to_have_text("Not an admin")
            expect(pg.locator("#app")).to_be_hidden()
            ctx.close()
        check("admin app: a non-admin sees 'Not an admin'", admin_not_admin)

        def admin_login():
            fill_login(adm, tail + "/admin/", a.user, a.password)
            expect(adm.locator("#app")).to_be_visible()
            expect(adm.locator("#pending .ad-empty")).to_have_text("No sign-ins waiting.")
            expect(adm.locator("#users [data-user]")).to_have_count(2)
            expect(adm.locator("#devices .dev-group").first).to_be_visible()
        check("admin app: admin logs in, sections shown", admin_login)

        def admin_blocked_public():
            r = httpx.get(f"{pub}/admin/")
            assert r.status_code == 404, r.status_code
            assert httpx.get(f"{pub}/admin/app.js").status_code == 404
            assert httpx.get(f"{pub}/api/admin/pending", headers=ah).status_code == 404
            assert httpx.get(f"{tail}/admin/").status_code == 200
        check("admin app: closed on the public port, open on the tailnet port", admin_blocked_public)

        # ---- Todo on the public origin ----
        def waiting_screen():
            fill_login(page, pub + "/todo/", a.user2, a.password2)
            expect(page.locator("#waiting")).to_be_visible()
            expect(page.locator("#waiting")).to_contain_text("Waiting for approval")
            expect(page.locator("#waiting")).to_contain_text("Ask the admin to approve this device and tell them this code. This page continues by itself.")
            expect(page.locator("#wait-code")).to_have_text(re.compile(r"^Code: \d{3} \d{3}$"))
            expect(page.locator("#login-form")).to_be_hidden()
            if shots:
                page.wait_for_timeout(900)  # the card fades in
                page.screenshot(path=str(shots / "todo-waiting-phone.png"))
        check("todo public: login shows the waiting screen", waiting_screen)

        def cancel():
            page.click("#wait-cancel")
            expect(page.locator("#login-form")).to_be_visible()
            expect(page.locator("#waiting")).to_be_hidden()
            expect(page.locator("#login-error")).to_have_text("")
            # the request stays pending on the server until it expires; clean it up
            for pnd in httpx.get(f"{tail}/api/admin/pending", headers=ah).json():
                httpx.post(f"{tail}/api/admin/pending/{pnd['id']}/reject", headers=ah)
        check("todo public: Cancel returns to the login form", cancel)

        def reject():
            fill_login(page, pub + "/todo/", a.user2, a.password2)
            expect(page.locator("#waiting")).to_be_visible()
            adm.reload()
            row = adm.locator("#pending [data-pending]")
            expect(row).to_have_count(1)
            expect(row).to_contain_text(a.user2)
            # the admin sees the same code as the device, and where the label comes from
            expect(row).to_contain_text(page.locator("#wait-code").inner_text())
            expect(row).to_contain_text("Compare this code with the device")
            expect(row).to_contain_text("named itself")
            row.locator("[data-act=reject]").click()
            expect(page.locator("#login-error")).to_contain_text("did not approve", timeout=T)
            expect(page.locator("#login-form")).to_be_visible()
            expect(page.locator("#waiting")).to_be_hidden()
        check("todo public: reject shows a message and the login form", reject)

        def approve():
            page.fill("#login-form input[name=password]", a.password2)
            page.click("#login-form button[type=submit]")
            expect(page.locator("#waiting")).to_be_visible()
            row = adm.locator("#pending [data-pending]")
            expect(row).to_have_count(1, timeout=T)
            expect(row).to_contain_text("pwa-")
            expect(row).to_contain_text("127.0.0.0/24")
            if shots:
                # one more waiting request so the admin page shows two rows
                httpx.post(f"{pub}/api/login", json={"username": a.user, "password": a.password, "device": "Pixel 8 Chrome"})
                expect(adm.locator("#pending [data-pending]")).to_have_count(2, timeout=T)
                adm.screenshot(path=str(shots / "admin-pending-desktop.png"), full_page=True)
                for pnd in httpx.get(f"{tail}/api/admin/pending", headers=ah).json():
                    if pnd["username"] == a.user:
                        httpx.post(f"{tail}/api/admin/pending/{pnd['id']}/reject", headers=ah)
                expect(adm.locator("#pending [data-pending]")).to_have_count(1, timeout=T)
            adm.locator("#pending [data-pending] [data-act=approve]").click()
            expect(page.locator("#app")).to_be_visible(timeout=T)
            expect(page.locator("#list-name")).not_to_have_text("Lists", timeout=T)
            expect(page.locator("#login")).to_be_hidden()
            expect(adm.locator("#pending .ad-empty")).to_be_visible(timeout=T)
            tok = page.evaluate("""() => new Promise((res) => { const r = indexedDB.open('todo');
                r.onsuccess = () => { const q = r.result.transaction('kv').objectStore('kv').get('token'); q.onsuccess = () => res(q.result); }; })""")
            assert tok
            me = httpx.get(f"{pub}/api/me", headers={"Authorization": f"Bearer {tok}"})
            assert me.status_code == 200 and me.json()["username"] == a.user2
            assert httpx.get(f"{tail}/api/me", headers={"Authorization": f"Bearer {tok}"}).status_code == 200  # tailnet accepts it
        check("todo public: approve in the admin app continues to the lists", approve)

        def devices_settings():
            # a second public device to revoke from settings
            r = httpx.post(f"{pub}/api/login", json={"username": a.user2, "password": a.password2, "device": "Second phone"}).json()
            approve_via_api()
            deadline = time.time() + 10
            while True:
                res = httpx.post(f"{pub}/api/login/pending", json={"pending_id": r["pending_id"], "secret": r["secret"]}).json()
                if res["status"] == "approved" or time.time() > deadline:
                    break
                time.sleep(0.3)
            second = res["token"]
            page.click("#settings-btn")
            page.click("#dlg-lists [data-act=settings]")
            page.click("#dlg-sub [data-page=devices]")
            rows = page.locator("#dlg-sub .dev-row")
            expect(rows).to_have_count(3)  # setup (tailnet), this device, second phone
            cur = page.locator("#dlg-sub .dev-row", has_text="This device")
            expect(cur).to_have_count(1)
            expect(cur.locator("[data-act=revoke-device]")).to_have_count(0)
            expect(cur).to_contain_text("Public")
            if shots:
                page.screenshot(path=str(shots / "todo-settings-devices-phone.png"))
            other = page.locator("#dlg-sub .dev-row", has_text="Second phone")
            page.once("dialog", lambda d: d.accept())
            other.locator("[data-act=revoke-device]").click()
            expect(rows).to_have_count(2)
            assert httpx.get(f"{pub}/api/me", headers={"Authorization": f"Bearer {second}"}).status_code == 401
            page.keyboard.press("Escape")
        check("todo public: settings list devices, Revoke signs another one out", devices_settings)

        def admin_devices_revoke():
            adm.reload()
            grp = adm.locator("#devices [data-devices-of=%s]" % a.user2)
            expect(grp).to_be_visible()
            dev = grp.locator("[data-device]", has_text="Public")
            expect(dev).to_have_count(1)
            expect(dev).to_contain_text("127.0.0.0/24")
            if shots:
                adm.screenshot(path=str(shots / "admin-devices-desktop.png"), full_page=True)
            adm.once("dialog", lambda d: d.accept())
            dev.locator("[data-act=revoke]").click()
            expect(grp.locator("[data-device]", has_text="Public")).to_have_count(0)
            # the public page notices on its next request and shows the login form
            page.reload()
            expect(page.locator("#login")).to_be_visible(timeout=T)
            expect(page.locator("#login-error")).to_contain_text("session ended")
        check("admin app: Revoke signs the public device out (next request shows login)", admin_devices_revoke)

        def tailnet_unchanged():
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            pg = ctx.new_page()
            fill_login(pg, tail + "/todo/", a.user2, a.password2)
            expect(pg.locator("#app")).to_be_visible()
            expect(pg.locator("#waiting")).to_be_hidden()
            pg.click("#settings-btn")
            expect(pg.locator("#dlg-lists [data-act=admin]")).to_have_count(0)
            ctx.close()
        check("todo tailnet: login unchanged, no admin entry in the menu", tailnet_unchanged)

        def admin_signin_attempts():
            # a failed public sign-in, a few probes, and the pending ones from the checks above show in the admin app
            assert httpx.post(f"{pub}/api/login", json={"username": "ghost-probe", "password": "wrong-pw"}).status_code == 401
            for path in ("/wp-login.php", "/wp-login.php", "/.git/config"):
                assert httpx.get(pub + path).status_code == 404
            assert httpx.get(f"{tail}/api/admin/signins", headers=ah).status_code == 200
            assert httpx.get(f"{pub}/api/admin/signins", headers=ah).status_code == 404
            adm.reload()
            ev = adm.locator("#signins-events [data-kind=fail]", has_text="ghost-probe")
            expect(ev).to_have_count(1, timeout=T)
            expect(ev).to_contain_text("Public")
            expect(ev).to_contain_text("127.0.0.1")
            expect(adm.locator("#signins-summary")).to_contain_text("Public: 1 failed")
            expect(adm.locator("#signins-summary")).to_contain_text("not-found requests")
            expect(adm.locator("#signins-days [data-day]").first).to_contain_text("/wp-login.php")
            if shots:
                adm.screenshot(path=str(shots / "admin-signins-desktop.png"), full_page=True)
        check("admin app: sign-in attempts show a failed public login and the probes", admin_signin_attempts)

        def admin_user_actions():
            adm.reload()
            card = adm.locator("#users [data-user=%s]" % a.user2)
            card.locator("[data-act=reset-pw]").click()
            card.locator("input[name=password]").fill("pw-bor-2")
            card.locator("form[data-form=password] button").click()
            expect(adm.locator("#toast")).to_contain_text("Password changed")
            r = httpx.post(f"{tail}/api/login", json={"username": a.user2, "password": "pw-bor-2"})
            assert r.status_code == 200
            httpx.post(f"{tail}/api/admin/users/{r.json()['user']['id']}/password", json={"password": a.password2}, headers=ah).raise_for_status()
            adm.fill("#add-form input[name=username]", "newbie")
            adm.fill("#add-form input[name=password]", "pw-newbie-123")
            adm.click("#add-form button[type=submit]")
            expect(adm.locator("#users [data-user=newbie]")).to_be_visible()
            adm.once("dialog", lambda d: d.accept())
            adm.locator("#users [data-user=newbie] [data-act=revoke-all]").click()
            expect(adm.locator("#toast")).to_contain_text("out everywhere")
        check("admin app: reset password, add user, log out everywhere", admin_user_actions)

        # ---- Calendar on the public origin ----
        def calendar_waiting():
            ctx = browser.new_context(viewport={"width": 390, "height": 844})
            pg = ctx.new_page()
            fill_login(pg, pub + "/calendar/", a.user2, a.password2)
            expect(pg.locator("#waiting")).to_be_visible()
            expect(pg.locator("#waiting")).to_contain_text("Ask the admin to approve this device")
            expect(pg.locator("#wait-code")).to_have_text(re.compile(r"^Code: \d{3} \d{3}$"))
            if shots:
                pg.wait_for_timeout(900)
                pg.screenshot(path=str(shots / "calendar-waiting-phone.png"))
            approve_via_api()
            expect(pg.locator("#app")).to_be_visible(timeout=T)
            expect(pg.locator("#login")).to_be_hidden()
            # devices page of the calendar settings
            pg.click("#me-btn")
            pg.click("#dlg-settings [data-page=devices]")
            expect(pg.locator("#dlg-settings .dev-row", has_text="This device")).to_have_count(1)
            ctx.close()
        check("calendar public: waiting screen, approve, devices page", calendar_waiting)

        browser.close()
    failed = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
