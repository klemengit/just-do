"""Playwright checks of the calendar against its built-in mock server (/calendar/?mock): no backend needed.

Serve web/ and run, for example:
    (cd web && python3 -m http.server 8877 --bind 127.0.0.1) &
    uv run --with playwright python web/calendar/tests/e2e_mock.py --base http://127.0.0.1:8877
"""
import argparse
import sys
import time

from playwright.sync_api import expect, sync_playwright

PHONE = {"viewport": {"width": 390, "height": 844}, "has_touch": True, "is_mobile": True}
results = []

# Holds a readwrite transaction on the events store for `ms`, as a sync that merges a large pull does.
HOLD_DB = """(ms) => new Promise((ok) => {
  const r = indexedDB.open('calendar');
  r.onsuccess = () => {
    const s = r.result.transaction(['events', 'outbox'], 'readwrite').objectStore('events');
    const end = Date.now() + ms;
    let n = 0;
    const spin = () => { if (Date.now() < end) s.get('hold-' + n++).onsuccess = spin; };
    spin();
    ok();
  };
})"""

# Stored copies of events titled `t`, and the event ids in the outbox.
STORED = """(t) => new Promise((ok) => {
  const r = indexedDB.open('calendar');
  r.onsuccess = () => {
    const tx = r.result.transaction(['events', 'outbox']);
    const a = tx.objectStore('events').getAll(), b = tx.objectStore('outbox').getAll();
    tx.oncomplete = () => ok({ events: a.result.filter((e) => e.title === t).map((e) => e.id),
                               outbox: [...new Set(b.result.filter((c) => c.fields.title === t).map((c) => c.id))] });
  };
})"""

MEM = "(t) => [...__cal.S.events.values()].filter((e) => e.title === t && !e.deleted).map((e) => e.id)"


def check(name, fn):
    t0 = time.time()
    try:
        fn()
        results.append((name, True))
        print(f"PASS  {name}  ({time.time() - t0:.1f} s)")
    except Exception as e:  # noqa: BLE001
        results.append((name, False))
        print(f"FAIL  {name}: {str(e).splitlines()[0] if str(e) else repr(e)}")


def open_page(p, base):
    ctx = p.chromium.launch().new_context(**PHONE)
    ctx.set_default_timeout(5000)
    page = ctx.new_page()
    page.on("pageerror", lambda e: print("PAGEERROR", e))

    def writable_google(route):  # the mock's Google calendar "Work" is read-only; make it writable
        r = route.fetch()
        route.fulfill(response=r, body=r.text().replace("writable: kind === 'local'", "writable: kind !== 'ics'"))

    page.route("**/tests/mock.js", writable_google)
    page.goto(base + "/calendar/?mock")
    page.wait_for_function("window.__cal && __cal.S.cals.size > 0")
    page.evaluate("__cal.setView('agenda')")
    return ctx, page


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    a = ap.parse_args()
    with sync_playwright() as p:
        ctx, page = open_page(p, a.base)

        def save_while_db_busy():
            title = "Busy save"
            page.evaluate("__cal.openEdit()")
            page.fill("#dlg-edit input.ttl", title)
            page.click("#dlg-edit .sp:has-text('Work')")
            page.evaluate(HOLD_DB, 2500)
            t0 = time.time()
            # Three quick saves (taps and Enter) while a sync transaction holds the database.
            page.evaluate("() => { const b = document.querySelector('#dlg-edit .sh-go'); b.click(); b.click(); b.click(); }")
            expect(page.locator("#dlg-edit")).not_to_be_visible(timeout=1000)
            expect(page.locator(".ag-row", has_text=title)).to_have_count(1, timeout=1000)
            assert time.time() - t0 < 1.5, "the event did not show before the write finished"
            time.sleep(3)
            ids = page.evaluate(MEM, title)
            stored = page.evaluate(STORED, title)
            assert len(ids) == 1 and stored["events"] == ids and stored["outbox"] in ([], ids), (ids, stored)
            expect(page.locator(".ag-row", has_text=title)).to_have_count(1)
        check("Save shows the event at once while the database is busy; repeated saves add it once", save_while_db_busy)

        def quick_add_twice():
            title = "Quick twice"
            page.tap("#fab")
            page.fill("#dlg-quick input.ttl", f"{title} 18:00")
            page.evaluate(HOLD_DB, 1500)
            page.evaluate("() => { const b = document.querySelector('#dlg-quick .sh-go'); b.click(); b.click(); }")
            expect(page.locator("#dlg-quick")).not_to_be_visible(timeout=1000)
            time.sleep(2)
            ids = page.evaluate(MEM, title)
            assert len(ids) == 1 and page.evaluate(STORED, title)["events"] == ids, ids
        check("Quick add pressed twice adds one event", quick_add_twice)

        def one_sync_at_a_time():
            res = page.evaluate("""async () => {
              const { syncNow } = await import('./sync.js');
              const real = window.fetch;
              let now = 0, max = 0, calls = 0;
              window.fetch = async (...args) => {
                if (!String(args[0]).includes('api/cal/sync')) return real(...args);
                calls++; max = Math.max(max, ++now);
                try { return await real(...args); } finally { now--; }
              };
              try {
                // Save, timer, coming back online, the page becoming visible: all at once.
                const runs = [syncNow(), syncNow(), syncNow()];
                dispatchEvent(new Event('online'));
                document.dispatchEvent(new Event('visibilitychange'));
                runs.push(syncNow());
                await Promise.all(runs);
                await new Promise((r) => setTimeout(r, 1500));
              } finally { window.fetch = real; }
              return { max, calls };
            }""")
            assert res["max"] == 1 and 1 <= res["calls"] <= 3, res
        check("Concurrent sync triggers send one /api/cal/sync at a time", one_sync_at_a_time)
        ctx.close()

    failed = [n for n, ok in results if not ok]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
