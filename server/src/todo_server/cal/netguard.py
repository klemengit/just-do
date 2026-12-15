"""Outbound-fetch guard for calendar sources (SSRF protection).

Every request, including each redirect hop, is resolved here, refused unless
all addresses are public, and sent to the checked IP (TLS name and Host header
stay those of the original host), so DNS cannot change between check and connect.
"""
from __future__ import annotations

import asyncio
import os

import httpx

from ..links import UnsafeURL, resolve_public


class BlockedAddress(httpx.ConnectError):
    """The target host is not a public address."""


def allow_private() -> bool:
    """Test-only escape hatch: TODO_ALLOW_PRIVATE_FETCH=1 disables the check."""
    return os.environ.get("TODO_ALLOW_PRIVATE_FETCH") == "1"


class GuardedTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport | None = None):
        self._inner = inner or httpx.AsyncHTTPTransport()
        self.blocked: str | None = None  # last refusal, for the caller to report

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if allow_private():
            return await self._inner.handle_async_request(request)
        host = request.url.host
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            ip = await asyncio.to_thread(resolve_public, host, port)
        except UnsafeURL as e:
            self.blocked = f"{host}: {e}"
            raise BlockedAddress(f"refused to connect to {host}: {e}", request=request) from e
        # Build a copy: the client reuses the original request to resolve redirects.
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=ip),
            headers=request.headers,  # keeps the original Host header
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return await self._inner.handle_async_request(pinned)

    async def aclose(self) -> None:
        await self._inner.aclose()
