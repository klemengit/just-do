import uuid

import pytest
from fastapi.testclient import TestClient

from todo_server import db
from todo_server.app import create_app


def uid() -> str:
    return str(uuid.uuid4())


class Client:
    def __init__(self, tc: TestClient, token: str, user: dict):
        self.tc, self.token, self.user = tc, token, user

    @property
    def h(self):
        return {"Authorization": f"Bearer {self.token}"}

    def get(self, path):
        return self.tc.get(path, headers=self.h)

    def post(self, path, json=None):
        return self.tc.post(path, json=json, headers=self.h)

    def put(self, path, json=None):
        return self.tc.put(path, json=json, headers=self.h)

    def patch(self, path, json=None):
        return self.tc.patch(path, json=json, headers=self.h)

    def delete(self, path):
        return self.tc.delete(path, headers=self.h)

    def sync(self, changes=(), since=0, pull=True):
        r = self.post("/api/sync", {"since": since, "pull": pull, "changes": list(changes)})
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture(autouse=True)
def fast_hash(monkeypatch):
    """Cheap argon2 parameters keep the suite fast."""
    from argon2 import PasswordHasher

    monkeypatch.setattr(db, "_hasher", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Item texts with URLs must never trigger a real fetch in tests."""
    from todo_server import links

    monkeypatch.setattr(links, "fetch_title", lambda url: None)
    from todo_server import push

    monkeypatch.setattr(push, "resolve_host", lambda host: None)  # no DNS in tests; the check itself has its own tests
    monkeypatch.setenv("CAL_PUSH_SEC", "0")  # tests push calendar changes explicitly


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "t.db"
    app = create_app(path, tmp_path / "web")
    tc = TestClient(app)
    conn = db.connect(path)
    for name in ("ana", "ben", "cy"):
        db.add_user(conn, name, "pw-" + name)
    yield tc, conn, tmp_path


@pytest.fixture
def tc(env):
    return env[0]


@pytest.fixture
def conn(env):
    return env[1]


@pytest.fixture
def login(tc):
    def _login(name):
        r = tc.post("/api/login", json={"username": name, "password": "pw-" + name, "device": "t"})
        assert r.status_code == 200, r.text
        return Client(tc, r.json()["token"], r.json()["user"])

    return _login


@pytest.fixture
def ana(login):
    return login("ana")


@pytest.fixture
def ben(login):
    return login("ben")


def make_list(c: Client, kind="tasks", name="L", ts=1000):
    lid = uid()
    c.sync([{"entity": "list", "id": lid, "ts": ts, "fields": {"name": name, "kind": kind}}])
    return lid


def make_item(c: Client, lid, text="milk", ts=1000, **extra):
    iid = uid()
    c.sync([{"entity": "item", "id": iid, "ts": ts, "fields": {"list_id": lid, "text": text, **extra}}])
    return iid


@pytest.fixture(autouse=True)
def _test_env(monkeypatch):
    """A fixed zone and store list for the tests; the server defaults to its own zone and no stores."""
    monkeypatch.setenv("TODO_TZ", "Europe/Ljubljana")  # several tests expect this zone
    monkeypatch.setenv("TODO_DEFAULT_STORES", "dm, Lidl, Hofer, Spar, Mercator")
