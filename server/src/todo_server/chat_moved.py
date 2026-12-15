"""/chat/ of the todo server when TODO_CHAT_URL is set: a page with the address of the chat service, and
a service worker that takes the old installed app out of the way, so that phones show the page and not the old app."""

from __future__ import annotations

import html
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response

NO_CACHE = {"Cache-Control": "no-cache"}

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The chat has moved</title>
<style>
:root{color-scheme:light dark}
body{font:17px/1.5 system-ui,sans-serif;max-width:30rem;margin:0 auto;padding:15vh 24px 24px}
h1{font-size:1.5rem;margin:0 0 .5rem}
a.go{display:inline-block;margin:.75rem 0;padding:.7rem 1.2rem;border-radius:10px;background:#2f6fde;color:#fff;text-decoration:none;font-weight:600}
small{opacity:.75;overflow-wrap:anywhere}
</style></head>
<body><h1>The chat has moved</h1>
<p>It is now its own app, with its own password. Open it, sign in, install it from there and allow notifications.
Then remove this old icon.</p>
<p><a class="go" href="@URL@">Open the chat</a><br><small>@URL@</small></p>
</body></html>
"""

SW = """// The chat has moved to another address. This worker replaces the one of the old app: it removes the old app's
// caches, then itself, and shows the page with the new address in open windows.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k.startsWith('chat-shell-')) await caches.delete(k);
    const scope = self.registration.scope;
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    await self.registration.unregister();
    for (const w of wins) if (w.url.startsWith(scope)) await w.navigate(scope).catch(() => {});
  })());
});
"""


def check_url(url: str | None) -> str:
    """The address of the chat service for the link. ValueError unless it is an http(s) URL."""
    u = urlsplit(url or "")
    if u.scheme not in ("https", "http") or not u.hostname:
        raise ValueError("TODO_CHAT_URL must be the http(s) address of the chat service")
    return url


def build_router(url: str) -> APIRouter:
    router = APIRouter()
    page = PAGE.replace("@URL@", html.escape(url, quote=True))

    @router.get("/chat", include_in_schema=False)
    def bare():
        return RedirectResponse("/chat/", status_code=307)

    @router.get("/chat/{path:path}", include_in_schema=False)
    def moved(path: str):
        if path == "sw.js":
            return Response(SW, media_type="text/javascript", headers=NO_CACHE)
        if "." in path and path != "index.html":  # files of the old app
            raise HTTPException(404, "not found")
        return HTMLResponse(page, headers=NO_CACHE)

    return router
