"""Async client for the todo server: sign in, admin calls, and devices."""

from __future__ import annotations

import httpx


class ApiError(Exception):
    """The server answered with an error status, or could not be reached (status 0)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Unauthorized(ApiError):
    """401: the token is missing, revoked or the password is wrong."""

    def __init__(self, message: str = "not signed in"):
        super().__init__(401, message)


def _detail(r: httpx.Response) -> str:
    try:
        d = r.json().get("detail")
        if isinstance(d, str) and d:
            return d
    except (ValueError, AttributeError):
        pass
    return f"server answered {r.status_code}"


class Api:
    def __init__(self, base_url: str, token: str | None = None, transport: httpx.AsyncBaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._client = httpx.AsyncClient(base_url=self.base_url, transport=transport, timeout=15.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, path: str, auth: bool = True, **kw):
        headers = {"Authorization": f"Bearer {self.token}"} if auth and self.token else {}
        try:
            r = await self._client.request(method, path, headers=headers, **kw)
        except httpx.HTTPError as e:
            raise ApiError(0, f"server not reachable ({type(e).__name__})") from e
        if r.status_code == 401:
            raise Unauthorized(_detail(r))
        if r.status_code >= 400:
            raise ApiError(r.status_code, _detail(r))
        if r.status_code == 204 or not r.content:
            return {}
        try:
            return r.json()
        except ValueError as e:
            raise ApiError(r.status_code, "server sent something that is not JSON") from e

    async def login(self, username: str, password: str, device: str = "just-do") -> dict:
        """Sign in; stores and returns the token's user. Raises ApiError for the public address (202)."""
        try:
            r = await self._client.post(
                "/api/login", json={"username": username, "password": password, "device": device}
            )
        except httpx.HTTPError as e:
            raise ApiError(0, f"server not reachable ({type(e).__name__})") from e
        if r.status_code == 202:
            raise ApiError(202, "this is the public address and needs approval; use the tailnet address")
        if r.status_code == 401:
            raise Unauthorized("wrong username or password")
        if r.status_code == 429:
            raise ApiError(429, "too many attempts, wait and try again")
        if r.status_code >= 400:
            raise ApiError(r.status_code, _detail(r))
        data = r.json()
        self.token = data["token"]
        return data.get("user") or {}

    async def me(self) -> dict:
        return await self._call("GET", "/api/me")

    async def pending(self) -> list[dict]:
        return await self._call("GET", "/api/admin/pending")

    async def approve(self, pid: str) -> None:
        await self._call("POST", f"/api/admin/pending/{pid}/approve")

    async def reject(self, pid: str) -> None:
        await self._call("POST", f"/api/admin/pending/{pid}/reject")

    async def devices(self, admin: bool) -> list[dict]:
        return await self._call("GET", "/api/admin/devices" if admin else "/api/me/devices")

    async def revoke_device(self, did: str, admin: bool) -> None:
        await self._call("DELETE", f"/api/admin/devices/{did}" if admin else f"/api/me/devices/{did}")

    async def signins(self) -> dict:
        return await self._call("GET", "/api/admin/signins")
