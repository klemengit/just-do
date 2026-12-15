import socket

import pytest
from conftest import make_item, make_list

from todo_server import links

real_fetch = links.fetch_title  # the autouse fixture replaces links.fetch_title


def test_parse_title_unescapes_and_collapses():
    body = "<html><head><title>\n  Tom &amp; Jerry\n   [1]  </title></head></html>"
    assert links.parse_title(body) == "Tom & Jerry [1]"


def test_parse_title_falls_back_to_og_and_trims():
    body = '<meta property="og:title" content="' + "x" * 200 + '">'
    t = links.parse_title(body)
    assert len(t) == links.MAX_TITLE and t.endswith("…")
    assert links.parse_title("<p>nothing</p>") is None


def test_bare_urls_skip_markdown_links_and_trailing_punctuation():
    text = "see [a](https://a.example/x) and https://b.example/p?q=1, then (https://c.example/z)."
    assert links.bare_urls(text) == ["https://b.example/p?q=1", "https://c.example/z"]


def test_rewrite_escapes_brackets_and_keeps_tail():
    out = links.rewrite("read https://b.example/p, ok", {"https://b.example/p": "A [b] c"})
    assert out == r"read [A \[b\] c](https://b.example/p), ok"


def test_rewrite_leaves_markdown_and_untitled():
    text = "[n](https://a.example) https://b.example"
    assert links.rewrite(text, {"https://a.example": "T"}) == text


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.1", "::1", "fe80::1", "::ffff:10.0.0.1"],
)
def test_private_addresses_refused(monkeypatch, ip):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (ip, 80))])
    with pytest.raises(links.UnsafeURL):
        links.resolve_public("evil.example", 80)


def test_public_address_allowed(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 80))])
    assert links.resolve_public("example.com", 80) == "93.184.216.34"


def test_fetch_refuses_private_without_connecting(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("127.0.0.1", 80))])

    def boom(*a, **k):
        raise AssertionError("connected")

    monkeypatch.setattr(socket, "create_connection", boom)
    assert real_fetch("http://localhost/x") is None
    assert real_fetch("ftp://example.com/x") is None


def test_redirect_to_private_is_refused(monkeypatch):
    def gai(host, *a, **k):
        return [(0, 0, 0, "", ("10.0.0.1" if host == "internal" else "93.184.216.34", 80))]

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    seen = []

    def fake_get(url, deadline):
        seen.append(url)
        links.resolve_public(links.urlsplit(url).hostname, 80)
        return 302, {"location": "http://internal/secret"}, b""

    monkeypatch.setattr(links, "_get", fake_get)
    assert real_fetch("http://public.example/") is None
    assert seen == ["http://public.example/", "http://internal/secret"]


def test_redirect_limit(monkeypatch):
    calls = []

    def fake_get(url, deadline):
        calls.append(url)
        return 302, {"location": "/next"}, b""

    monkeypatch.setattr(links, "_get", fake_get)
    assert real_fetch("http://a.example/") is None
    assert len(calls) == links.MAX_REDIRECTS + 1


def test_title_replaces_url_and_syncs(monkeypatch, ana):
    monkeypatch.setattr(links, "fetch_title", lambda url: "Example Domain")
    lid = make_list(ana)
    cur = ana.sync()["cursor"]
    iid = make_item(ana, lid, "read https://example.com/x today")
    links.drain()
    items = {i["id"]: i for i in ana.sync(since=cur)["items"]}
    assert items[iid]["text"] == "read [Example Domain](https://example.com/x) today"


def test_title_applies_after_rest_patch(monkeypatch, ana):
    monkeypatch.setattr(links, "fetch_title", lambda url: "T")
    lid = make_list(ana)
    iid = make_item(ana, lid, "plain")
    assert ana.patch(f"/api/items/{iid}", {"text": "https://e.example/a"}).status_code == 200
    links.drain()
    items = ana.sync()["items"]
    assert [i for i in items if i["id"] == iid][0]["text"] == "[T](https://e.example/a)"


def test_no_title_leaves_text(ana):
    lid = make_list(ana)
    iid = make_item(ana, lid, "https://e.example/a")
    links.drain()
    assert [i for i in ana.sync()["items"] if i["id"] == iid][0]["text"] == "https://e.example/a"


def test_user_edit_during_fetch_is_not_clobbered(monkeypatch, ana, env):
    _, _, tmp_path = env
    lid = make_list(ana)
    iid = make_item(ana, lid, "https://e.example/a")
    links.drain()

    def slow(url):
        # the user edits while the fetch is in flight
        ana.sync([{"entity": "item", "id": iid, "ts": 5000, "fields": {"text": "my own words"}}])
        return "Title"

    monkeypatch.setattr(links, "fetch_title", slow)
    assert links.process(tmp_path / "t.db", iid, "https://e.example/a") is False
    assert [i for i in ana.sync()["items"] if i["id"] == iid][0]["text"] == "my own words"
