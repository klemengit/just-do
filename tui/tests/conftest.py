import json
import os
import time

import httpx
import pytest

# A folder for screenshots of the test screens; empty: none are made.
SHOTS = os.environ.get("JUST_DO_SHOTS", "")


def now_ms() -> int:
    return int(time.time() * 1000)


class FakeServer:
    """Just enough of the todo server for the app: login, me and the admin endpoints."""

    def __init__(self, admin: bool = True):
        self.admin = admin
        self.password = "pw-12345678"
        self.tokens = {"tok-good"}
        self.calls: list[tuple[str, str, str]] = []  # method, path, bearer token
        self.fail_network = False
        self.pending = [
            {"id": "aaaa11112222", "user_id": 2, "username": "ana", "display_name": "Ana", "label": "Pixel 7",
             "ip": "93.103.12.0", "named": "Pixel 7", "ua": "Android Chrome", "code": "482913",
             "created_at": now_ms() - 60_000, "expires_at": now_ms() + 12 * 60_000},
        ]
        self.devices = [
            {"id": "d1d1d1d1d1d1", "label": "just-do", "route": "tailnet", "created_at": now_ms() - 86_400_000,
             "last_used_at": now_ms() - 5_000, "last_ip": "100.64.1.0", "current": True, "user_id": 1,
             "username": "ana"},
            {"id": "d2d2d2d2d2d2", "label": "Android Chrome", "route": "public", "created_at": now_ms() - 5 * 86_400_000,
             "last_used_at": now_ms() - 3 * 3_600_000, "last_ip": "93.103.12.0", "current": False, "user_id": 2,
             "username": "ana"},
        ]
        day = {"tailnet": {"ok": 4, "fail": 1}, "public": {"pending": 2, "approved": 1, "rejected": 1, "fail": 3},
               "not_found": 12, "top_paths": []}
        self.signins = {
            "events": [
                {"id": 3, "at": now_ms() - 60_000, "route": "public", "username": "ana", "ip": "93.103.12.0",
                 "kind": "pending"},
                {"id": 2, "at": now_ms() - 3_600_000, "route": "public", "username": "root", "ip": "5.6.7.0",
                 "kind": "fail"},
                {"id": 1, "at": now_ms() - 7_200_000, "route": "tailnet", "username": "ana", "ip": "100.64.1.2",
                 "kind": "ok"},
            ],
            "days": [dict(day, day=f"2026-11-{27 - i:02d}") for i in range(30)],
        }

    def user(self):
        return {"id": 1, "username": "ana", "is_admin": self.admin}

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.fail_network:
            raise httpx.ConnectError("down")
        path = req.url.path
        auth = req.headers.get("authorization", "").removeprefix("Bearer ")
        self.calls.append((req.method, path, auth))
        if path == "/api/login":
            body = json.loads(req.content)
            if body.get("password") != self.password:
                return httpx.Response(401, json={"detail": "bad credentials"})
            return httpx.Response(200, json={"token": "tok-good", "user": self.user()})
        if auth not in self.tokens:
            return httpx.Response(401, json={"detail": "not signed in"})
        if path.startswith("/api/admin/") and not self.admin:
            return httpx.Response(403, json={"detail": "admin only"})
        m = req.method
        if path == "/api/me":
            return httpx.Response(200, json=self.user())
        if path == "/api/admin/pending":
            return httpx.Response(200, json=self.pending)
        for verb in ("approve", "reject"):
            if m == "POST" and path.startswith("/api/admin/pending/") and path.endswith("/" + verb):
                pid = path.split("/")[-2]
                self.pending = [p for p in self.pending if p["id"] != pid]
                return httpx.Response(200, json={})
        if path in ("/api/admin/devices", "/api/me/devices") and m == "GET":
            rows = self.devices if self.admin else [d for d in self.devices if d["user_id"] == 1]
            return httpx.Response(200, json=rows)
        if m == "DELETE" and "/devices/" in path:
            did = path.rsplit("/", 1)[1]
            self.devices = [d for d in self.devices if d["id"] != did]
            return httpx.Response(200, json={})
        if path == "/api/admin/signins":
            return httpx.Response(200, json=self.signins)
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture
def server():
    return FakeServer()


@pytest.fixture(autouse=True)
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("JUST_DO_CONFIG_DIR", str(tmp_path / "cfg"))
    return tmp_path
