import os
import stat

from justdo import store
from justdo.fmt import ago, big, left


def test_server_comes_from_the_arg_or_the_config_and_ignores_other_keys(tmp_path):
    assert store.resolve_server(None) == ""
    assert store.resolve_server("http://a/") == "http://a"
    store.config_dir().mkdir(parents=True)
    store.config_path().write_text('server = "https://host:8443/"\nchat_server = "http://chat"\n')
    assert store.read_server() == "https://host:8443"
    assert store.resolve_server(None) == "https://host:8443"
    assert store.resolve_server("http://a") == "http://a"
    store.config_path().write_text("not [valid")
    assert store.read_server() is None


def test_agent_config_is_not_a_fallback(dirs, monkeypatch):
    monkeypatch.setenv("TODO_AGENT_CONFIG", str(dirs / "agent.toml"))
    (dirs / "agent.toml").write_text('url = "http://chat:8444"\n')
    assert store.resolve_server(None) == ""


def test_token_file_modes():
    store.save_token("tok-1", "ana")
    d = store.config_dir()
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(d / "token").st_mode) == 0o600
    assert store.load_token() == "tok-1" and store.last_username() == "ana"
    store.clear_token()
    assert store.load_token() is None


def test_formatting():
    now = 1_000_000.0
    assert ago((now - 7200) * 1000, now) == "2 h ago"
    assert ago(None) == "-"
    assert left((now + 240) * 1000, now) == "4 min"
    assert left((now - 1) * 1000, now) == "expired"
    assert big("12").count("\n") == 2
