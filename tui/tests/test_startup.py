"""`jd` must draw its first frame at once: nothing slow at import time, and the screen rules stay fast.

When one of these fails, move the new import inside the function that needs it.
"""

import subprocess
import sys
import time

from justdo import tasks

# only needed after the first frame (or not by `jd` at all)
LATE = {"urllib.request", "http.client", "ssl", "email", "uuid", "getpass", "subprocess", "asyncio", "textual",
        "justdo.quickadd", "justdo.notify"}
IMPORT_MS = 25  # about 1.8x the time measured (14 ms); the old 34 ms must fail
VIEWS_MS = 50  # measured: 4 ms


def importtime() -> dict[str, float]:
    """Module name -> cumulative ms, for `import justdo.tasks` in a new Python."""
    out = subprocess.run([sys.executable, "-X", "importtime", "-c", "import justdo.tasks"],
                         capture_output=True, text=True, check=True).stderr
    rows = (line.removeprefix("import time:").split("|") for line in out.splitlines() if line.startswith("import time:"))
    return {name.strip(): int(total) / 1000 for _, total, name in rows if total.strip().isdigit()}


def test_start_imports_nothing_late():
    found = sorted(LATE & importtime().keys())
    assert not found, f"imported at start: {found}. Import it inside the function that needs it."


def test_import_time():
    ms = min(importtime()["justdo.tasks"] for _ in range(3))
    assert ms < IMPORT_MS, (f"import justdo.tasks takes {ms:.0f} ms (budget {IMPORT_MS}). "
                            "Move the new import inside the function that needs it.")


def test_views_time():
    items = []
    for n in range(2000):  # 50 projects with 9 steps each, the rest single tasks
        i = {"id": str(n), "list_id": "t", "text": f"task {n}", "position": n, "created_at": n}
        if n < 50:
            i["kind"] = "project"
        elif n < 500:
            i["parent_id"] = str(n % 50)
        elif n % 7 == 0:
            i["due"] = "2000-01-01"
        items.append(i)
    data = {"me": {"tasks_id": "t", "today_on": True}, "items": items,
            "lists": [{"id": "t", "kind": "tasks", "name": "Tasks"}, {"id": "in", "kind": "tasks", "name": "Inbox"}]}

    def once() -> float:
        t = time.perf_counter()
        m = tasks.Model(data)
        for v, _, _ in tasks.VIEWS:
            m.view(v)
        return (time.perf_counter() - t) * 1000

    ms = min(once() for _ in range(3))
    assert ms < VIEWS_MS, f"building all screens of 2000 items takes {ms:.0f} ms (budget {VIEWS_MS})"
