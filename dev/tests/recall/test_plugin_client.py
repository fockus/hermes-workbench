"""hermes-recall plugin client and scope (spec Task 7): a real fake service on 127.0.0.1, a real temporary
filesystem and projects.db."""

import time

import pytest
from rc_plugin_fakes import FakeService, make_projects_db, serving

from recall.plugin import scope
from recall.plugin.client import Client, Unavailable

SCOPE = {"kind": "project", "project_id": "shop"}


def test_search_sends_the_documented_body_and_returns_the_answer():
    with serving() as fake:
        out = Client(fake.url).search("default", SCOPE, "how did we do retries", 5, False)
    (request,) = fake.requests
    assert (request["method"], request["path"], request["type"]) == ("POST", "/v1/search", "application/json")
    assert request["body"] == {"profile": "default", "scope": SCOPE, "query": "how did we do retries", "k": 5,
                               "all_scopes": False}
    assert out["hits"] == fake.hits


def test_index_turn_posts_the_messages_and_returns_nothing():
    messages = [{"role": "user", "text": "hi", "ts": 1.5}]
    with serving() as fake:
        out = Client(fake.url).index_turn("default", "s-1", "shop", messages)
    assert out is None
    assert fake.requests[0]["path"] == "/v1/index/turn"
    assert fake.requests[0]["body"] == {"profile": "default", "session_id": "s-1", "project_id": "shop",
                                        "messages": messages}


def test_delete_session_returns_the_removed_count_and_quotes_the_id():
    with serving() as fake:
        removed = Client(fake.url).delete_session("other bot", "s/1")
    assert removed == 3
    assert (fake.requests[0]["method"], fake.requests[0]["path"], fake.requests[0]["query"]) == (
        "DELETE", "/v1/sessions/s%2F1", "profile=other%20bot")


def test_status_returns_the_service_report():
    with serving() as fake:
        assert Client(fake.url).status() == fake.status


@pytest.mark.parametrize("reply, reason", [
    ((500, {"error": "boom"}), "boom"),
    ((409, {"error": "index_outdated"}), "index_outdated"),
    ((200, None), "not JSON"),
])
def test_an_error_answer_or_a_body_that_is_not_json_is_unavailable(reply, reason):
    with serving() as fake:
        fake.reply = reply
        if reply[1] is None:
            fake.raw = b"<html>not json</html>"
        with pytest.raises(Unavailable, match=reason):
            Client(fake.url).search("default", SCOPE, "q", 8, False)


def test_a_refused_connection_is_unavailable():
    fake = FakeService()  # bound but never served, then closed: nothing listens on the port
    fake.server.server_close()
    with pytest.raises(Unavailable):
        Client(fake.url).status()


def test_a_reply_slower_than_the_timeout_is_unavailable_within_the_timeout():
    with serving() as fake:
        fake.delay = 2.0
        start = time.perf_counter()
        with pytest.raises(Unavailable):
            Client(fake.url, timeout=0.3).status()
        assert time.perf_counter() - start <= 0.8


def test_a_per_call_timeout_overrides_the_default():
    with serving() as fake:
        fake.delay = 1.0
        start = time.perf_counter()
        with pytest.raises(Unavailable):
            Client(fake.url, timeout=5).search("default", SCOPE, "q", 8, False, timeout=0.2)
        assert time.perf_counter() - start <= 0.7


def test_a_url_that_is_not_http_is_unavailable_and_reads_no_file(tmp_path):
    (tmp_path / "x.json").write_text("{}")
    with pytest.raises(Unavailable):
        Client(tmp_path.as_uri()).status()


def test_a_folder_below_a_memory_bank_outside_any_project_is_a_folder_scope_without_a_project(tmp_path):
    (tmp_path / "shop" / ".memory-bank").mkdir(parents=True)
    deep = tmp_path / "shop" / "src" / "cart"
    deep.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    assert scope.resolve(str(deep), home) == {"kind": "folder", "project_id": None}


def test_a_folder_known_only_to_projects_db_is_that_project(tmp_path):
    home, folder = tmp_path / "home", tmp_path / "work" / "shop"
    home.mkdir()
    (folder / "src").mkdir(parents=True)
    make_projects_db(home, "shop", folder)
    assert scope.resolve(str(folder / "src"), home) == {"kind": "project", "project_id": "shop"}


def test_a_memory_bank_folder_of_a_hermes_project_is_a_folder_scope_with_the_project_slug(tmp_path):
    home, folder = tmp_path / "home", tmp_path / "work" / "folder-name"
    home.mkdir()
    (folder / ".memory-bank").mkdir(parents=True)
    make_projects_db(home, "shop", folder)
    assert scope.resolve(str(folder / "src"), home) == {"kind": "folder", "project_id": "shop"}


def test_a_folder_in_neither_is_general(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    make_projects_db(home, "shop", tmp_path / "elsewhere")
    (tmp_path / "plain").mkdir()
    assert scope.resolve(str(tmp_path / "plain"), home) == {"kind": "general"}


def test_a_corrupt_projects_db_falls_through_to_general(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "projects.db").write_bytes(b"this is not a sqlite database" * 20)
    (tmp_path / "plain").mkdir()
    assert scope.resolve(str(tmp_path / "plain"), home) == {"kind": "general"}


def test_a_proxy_in_the_environment_is_never_used_for_the_local_service(monkeypatch):
    with serving() as proxy, serving() as fake:
        for name in ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("http_proxy", proxy.url)
        assert Client(fake.url).status() == fake.status
    assert not proxy.requests and len(fake.requests) == 1


@pytest.mark.parametrize("url", ["http://example.com:8765", "http://10.0.0.5:8765", "http://127.0.0.1:notaport"])
def test_a_service_url_that_is_not_loopback_is_unavailable_without_a_connection(url):
    with pytest.raises(Unavailable, match="loopback"):
        Client(url).status()


def test_a_cut_short_error_body_is_unavailable_not_an_exception():
    with serving() as fake:
        fake.reply, fake.raw, fake.declared = (500, {}), b'{"error": "bo', 200
        with pytest.raises(Unavailable, match="HTTP 500"):
            Client(fake.url).status()


def test_an_empty_success_body_is_unavailable():
    with serving() as fake:
        fake.reply, fake.raw = (200, {}), b""
        with pytest.raises(Unavailable, match="empty"):
            Client(fake.url).search("default", SCOPE, "q", 8, False)
        with pytest.raises(Unavailable, match="empty"):
            Client(fake.url).index_turn("default", "s", None, [])
