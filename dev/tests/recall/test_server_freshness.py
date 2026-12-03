"""hermes-recall service freshness (spec Task 6, RC-IDX backlog a): the 5-minute rule before a search is a
reconcile of the profile's files, not a catch-up, so a turn indexed live for a session that state.db does
not hold yet survives it. A real server, store and indexer in a temporary HERMES_HOME; time.time shifted."""

import socket
import threading
import time

import pytest
from rc_world import add_session, msg, wiki, write
from test_server import call, eventually, found, serve


def test_live_indexed_session_survives_the_5_minute_rule(recall_home, monkeypatch):
    note = write(recall_home / ".memory-bank" / "plan.md", "# Plan\nthe heron release ships monday\n")
    add_session(recall_home, "s-old", [msg("user", "an older session")])  # state.db exists and is readable
    offset, real = [0.0], time.time
    monkeypatch.setattr(time, "time", lambda: real() + offset[0])
    with serve(recall_home) as srv:
        code, _ = call(srv, "POST", "/v1/index/turn", {
            "profile": "default", "session_id": "s-live", "project_id": None,
            "messages": [{"role": "user", "text": "the gecko build ships seven", "ts": time.time()}]})
        assert code == 202 and found(srv, "gecko build", "gecko")
        write(note, "# Plan\nthe egret release ships friday\n")
        offset[0] += 301

        edited = found(srv, "egret release", "egret")
        live = found(srv, "gecko build", "gecko")

    assert edited and live and live[0]["ref"] == "s-live"


def test_a_search_from_a_named_profile_drops_a_deleted_shared_wiki_page(recall_home, monkeypatch):
    page = write(wiki(recall_home / "llm-wiki") / "wiki" / "pelican.md", "# Pelican\nthe pelican glossary entry\n")
    (recall_home / "profiles" / "work").mkdir(parents=True)
    offset, real = [0.0], time.time
    monkeypatch.setattr(time, "time", lambda: real() + offset[0])
    query = {"profile": "work", "scope": {"kind": "general", "project_id": None}, "query": "pelican glossary"}
    with serve(recall_home) as srv:
        before = call(srv, "POST", "/v1/search", query)[1]["hits"]
        page.unlink()
        offset[0] += 301
        after = call(srv, "POST", "/v1/search", query)[1]["hits"]

    assert [h["source"] for h in before] == ["wiki"] and after == []


def test_a_busy_port_starts_no_background_work(recall_home):
    from hermes_recall.server import create_server

    add_session(recall_home, "s1", [msg("user", "hello there")])
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        with pytest.raises(OSError):
            create_server(recall_home, port=busy.getsockname()[1])

    assert not (recall_home / "recall").exists()


def test_close_during_the_start_up_catch_up_stops_it_before_the_next_profile(recall_home, monkeypatch):
    from hermes_recall import sources
    from hermes_recall.server import create_server

    (recall_home / "profiles" / "work").mkdir(parents=True)
    entered, held, real = threading.Event(), threading.Event(), sources.sessions
    monkeypatch.setattr(sources, "sessions", lambda *a, **k: (entered.set(), held.wait(10), real(*a, **k))[2])
    srv = create_server(recall_home, port=0)
    assert entered.wait(5)
    closer = threading.Thread(target=srv.server_close)
    closer.start()
    assert eventually(srv.engine.stop.is_set)
    held.set()
    closer.join(10)

    assert not closer.is_alive() and not any(t.is_alive() for t in threading.enumerate() if t.name == "recall-start")
    assert not (recall_home / "recall" / "work.sqlite").exists()
