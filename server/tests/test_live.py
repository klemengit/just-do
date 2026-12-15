"""GET /api/events: a `changed` event reaches members of a changed list only."""

import asyncio

from conftest import make_item, make_list


class Stream:
    """Drive the ASGI app directly: the test client would wait for the end of an endless body."""

    def __init__(self, app, token=None):
        headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
        self.scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
            "path": "/api/events", "raw_path": b"/api/events", "query_string": b"", "headers": headers,
            "server": ("t", 80), "client": ("c", 1), "scheme": "http", "root_path": "",
        }
        self.app, self.chunks, self.status, self.headers = app, asyncio.Queue(), None, {}
        self.gone = asyncio.Event()

    async def __aenter__(self):
        async def receive():
            await self.gone.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            if msg["type"] == "http.response.start":
                self.status = msg["status"]
                self.headers = {k.decode(): v.decode() for k, v in msg["headers"]}
            elif msg["type"] == "http.response.body" and msg.get("body"):
                await self.chunks.put(msg["body"].decode())

        self.task = asyncio.create_task(self.app(self.scope, receive, send))
        return self

    async def __aexit__(self, *exc):
        self.gone.set()
        try:
            await asyncio.wait_for(self.task, 2)
        except asyncio.TimeoutError:
            self.task.cancel()

    async def event(self, timeout=2.0):
        return await asyncio.wait_for(self.chunks.get(), timeout)

    async def quiet(self, timeout=0.3):
        try:
            await asyncio.wait_for(self.chunks.get(), timeout)
        except asyncio.TimeoutError:
            return True
        return False


def run_in_thread(fn, *a):
    return asyncio.get_running_loop().run_in_executor(None, fn, *a)


def test_requires_auth(tc):
    async def go():
        async with Stream(tc.app) as s:
            await asyncio.sleep(0.1)
            assert s.status == 401

    asyncio.run(go())


def test_member_is_notified_and_outsider_is_not(tc, login):
    ana, ben, cy = login("ana"), login("ben"), login("cy")
    shared = make_list(ana, name="shared")
    ana.post(f"/api/lists/{shared}/members", {"username": "ben"})
    private = make_list(ana, name="private")

    async def go():
        async with Stream(tc.app, ben.token) as sb, Stream(tc.app, cy.token) as sc:
            first = await sb.event()
            assert "event: changed" in first
            assert sb.status == 200
            assert sb.headers["content-type"].startswith("text/event-stream")
            assert sb.headers["cache-control"] == "no-cache"
            assert sb.headers["x-accel-buffering"] == "no"
            await sc.event()  # cy also gets the initial one
            # write to the shared list
            await run_in_thread(make_item, ana, shared, "milk")
            assert "event: changed" in await sb.event()
            assert await sc.quiet()
            # write to a list ben is not in
            await run_in_thread(make_item, ana, private, "secret")
            assert await sb.quiet()

    asyncio.run(go())


def test_removed_member_is_notified(tc, login):
    ana, ben = login("ana"), login("ben")
    lid = make_list(ana)
    ana.post(f"/api/lists/{lid}/members", {"username": "ben"})

    async def go():
        async with Stream(tc.app, ben.token) as sb:
            await sb.event()
            await run_in_thread(ana.delete, f"/api/lists/{lid}/members/{ben.user['id']}")
            assert "event: changed" in await sb.event()

    asyncio.run(go())
