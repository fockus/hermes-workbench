"""hermes-recall session summaries and attachments, review fixes (spec Task 9; REQ-002, REQ-003, REQ-004): the
summary route pin, delete epochs, shutdown wait, bounded timeout, inline notes and the strict project scope."""

# ruff: noqa: F401, F811 -- fixtures imported from rc_summary_fakes are used by name

import threading
import time

import pytest
from rc_plugin_fakes import serving
from rc_summary_fakes import (ANSWER, MAIN, TASK_BLOCK, docs, finalize, home, ingest, main_route, note,
                              registered, runtime)
from rc_trigger_fakes import COMPACTION, LlmCtx, fire, wiki_calls
from rc_world import add_session, msg, wiki, write

from recall.plugin import attachments, summaries
from recall.plugin.client import Client


def posted_paths(fake):
    return [(r["method"], r["path"]) for r in fake.requests]


@pytest.mark.parametrize("route", [
    ({"provider": "deepseek"}, MAIN),
    ({"model": "gpt-5"}, MAIN),
    ({"provider": MAIN[0], "model": "gpt-5"}, MAIN),
    ({**TASK_BLOCK, "fallback_chain": [{"provider": "openrouter", "model": "x"}]}, MAIN),
    (TASK_BLOCK, ("", "")),
    (TASK_BLOCK, (MAIN[0], "")),
])
def test_a_transcript_is_not_sent_when_the_route_could_leave_the_main_model(home, monkeypatch, route):
    add_session(home, "s-1", [msg("user", "hello there"), msg("assistant", "hi")])
    monkeypatch.setattr(summaries, "_host_route", lambda: route)
    with serving() as fake:
        ctx = registered(fake.url, home)
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert ctx.llm.calls == [] and fake.requests == []


def test_a_transcript_is_not_sent_when_the_host_route_cannot_be_read(home, monkeypatch):
    add_session(home, "s-1", [msg("user", "hello there")])

    def broken():
        raise ImportError("no host")

    monkeypatch.setattr(summaries, "_host_route", broken)
    with serving() as fake:
        ctx = registered(fake.url, home)
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert ctx.llm.calls == [] and fake.requests == []


def test_a_session_summary_that_finishes_after_the_session_was_deleted_is_not_posted(home):
    add_session(home, "s-1", [msg("user", "hello there"), msg("assistant", "hi")])
    started, release = threading.Event(), threading.Event()
    with serving() as fake:
        ctx = registered(fake.url, home)
        answer = ctx.llm.complete

        def slow(*a, **kw):
            started.set()
            release.wait(5)
            return answer(*a, **kw)

        ctx.llm.complete = slow
        finalize(ctx, "s-1")
        assert started.wait(5)
        fire(ctx, "on_session_delete", session_id="s-1")
        release.set()
        time.sleep(0.4)
    assert posted_paths(fake) == [("DELETE", "/v1/sessions/s-1")]


def test_a_compaction_summary_read_before_a_delete_is_not_posted_after_it(home, monkeypatch):
    add_session(home, "s-1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    started, release = threading.Event(), threading.Event()
    real = summaries.state_db.compaction_summary

    def slow(*a, **kw):
        started.set()
        release.wait(5)
        return real(*a, **kw)

    monkeypatch.setattr(summaries.state_db, "compaction_summary", slow)
    with serving() as fake:
        ctx = registered(fake.url, home)
        fire(ctx, "post_compaction", session_id="s-1", kind="summarize")
        assert started.wait(5)
        fire(ctx, "on_session_delete", session_id="s-1")
        release.set()
        time.sleep(0.4)
    assert ("POST", "/v1/index/compaction") not in posted_paths(fake)


def test_a_shutdown_finalize_waits_for_the_summary_and_an_ordinary_one_does_not(home):
    add_session(home, "s-1", [msg("user", "hello there"), msg("assistant", "hi")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        answer = ctx.llm.complete
        ctx.llm.complete = lambda *a, **kw: (time.sleep(0.5), answer(*a, **kw))[1]
        start = time.perf_counter()
        fire(ctx, "on_session_finalize", session_id="s-1", platform="cli", reason="new_session")
        ordinary = time.perf_counter() - start, bool(fake.posts("/v1/index/session-end"))
        add_session(home, "s-2", [msg("user", "hello there"), msg("assistant", "hi")])
        fire(ctx, "on_session_finalize", session_id="s-2", platform="cli", reason="shutdown")
        waited = [r["body"]["session_id"] for r in fake.posts("/v1/index/session-end")]
    assert ordinary[0] < 0.3 and not ordinary[1]
    assert "s-2" in waited


def test_a_summary_call_carries_a_bounded_timeout(home):
    add_session(home, "s-1", [msg("user", "hello there")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert 0 < ctx.llm.calls[0]["timeout"] <= 30


def inline_note(path, name="notes.txt"):
    return ("[The user sent a text document: '%s'. Its content has been included below. "
            "The file is also saved at: %s]\n\n[Content of %s]:\nplain notes" % (name, path, name))


def test_a_plain_text_attachment_with_inlined_content_is_ingested(home, docs, runtime):
    shared = wiki(home / "llm-wiki")
    txt = write(docs / "doc_9_inline.txt", "plain notes")
    ctx = LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime))
    assert attachments.NOTE.search(inline_note(txt))
    ingest(ctx, inline_note(txt), home)
    assert [line.split("|")[:2] for line in wiki_calls(runtime)] == [["ingest", str(shared)]]
    ingest(ctx, inline_note("/etc/hosts"), home)  # the cache check still holds
    assert len(wiki_calls(runtime)) == 1


def test_an_unreadable_projects_db_ingests_nothing_instead_of_using_the_shared_wiki(home, docs, runtime):
    wiki(home / "llm-wiki")
    work = home.parent / "work"
    (work / ".memory-bank").mkdir()
    (home / "projects.db").write_bytes(b"this is not a sqlite database" * 20)
    txt = write(docs / "doc_10_scope.txt", "secret project notes")
    with serving() as fake:
        ctx = registered(fake.url, home, cwd=work, wiki_runtime_root=str(runtime))
        fire(ctx, "pre_llm_call", session_id="s", user_message=note(txt, "n.txt"), is_first_turn=False)
        time.sleep(0.5)
    assert wiki_calls(runtime) == [] and not list((home / "llm-wiki" / "raw").rglob("*.txt"))


def test_a_missing_projects_db_is_no_project_but_an_unreadable_one_is_an_error(home):
    from recall.plugin import scope

    work = home.parent / "work"
    (work / ".memory-bank").mkdir()
    assert scope.resolve(work, home, strict=True) == {"kind": "folder", "project_id": None}
    (home / "projects.db").write_bytes(b"not sqlite" * 50)
    assert scope.resolve(work, home) == {"kind": "folder", "project_id": None}
    with pytest.raises(scope.Unreadable):
        scope.resolve(work, home, strict=True)


def test_a_llm_that_is_not_hermes_s_has_no_route_to_check(home, monkeypatch):
    add_session(home, "s-1", [msg("user", "hello there")])
    monkeypatch.setattr(summaries, "_host_route", lambda: ({}, ("anthropic", "main")))
    with serving() as fake:
        ctx = registered(fake.url, home)
        calls = []
        answer = type("R", (), {"text": ANSWER})()
        ctx.llm = type("OtherLlm", (), {"complete": lambda self, m, **kw: calls.append(m) or answer})()
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert len(calls) == 1 and fake.posts("/v1/index/session-end")
