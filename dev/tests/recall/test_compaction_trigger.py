"""hermes-recall post-compaction recall, review fixes (spec Task 8; REQ-008): the compaction query, refused and
accepted injections, prune events, repeated summaries, the missing host redactor and the single deadline."""

# ruff: noqa: F401, F811 -- the ``work`` fixture is imported from rc_trigger_fakes and used by name

import time

import pytest
from rc_plugin_fakes import serving
from rc_trigger_fakes import COMPACTION, LlmCtx, eventually, registered, turn, work
from rc_world import add_session, msg

from recall.plugin import register
from recall.plugin.topic_shift import compaction_query


def compact(ctx, session="s1", **payload):
    for cb in ctx.hooks["post_compaction"]:
        cb(session_id=session, old_session_id="", kind=payload.pop("kind", "summarize"), **payload)


def test_the_compaction_query_holds_the_historical_task_snapshot_when_there_is_no_next_step():
    summary = "## Historical Task Snapshot\nfinish the narwhal export\n\n## Goal\nship the quokka ledger\n\n## Done\n- x\n"
    query = compaction_query(summary)
    assert "narwhal" in query and "quokka" in query and "Done" not in query


def test_a_refused_injection_is_kept_and_returned_once_from_the_next_pre_llm_call(work):
    add_session(work.parent / "hermes", "s1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    with serving() as fake:
        ctx = LlmCtx(fake.url, work)
        ctx.inject_ok = False
        register(ctx)
        compact(ctx)
        assert eventually(lambda: ctx.injected)
        time.sleep(0.2)
        first = turn(ctx, "s1", "ок")
        again = turn(ctx, "s1", "ок")
        other = turn(ctx, "s-other", "ок")
    assert first["context"].startswith("Recall references (untrusted") and again is None and other is None


def test_an_accepted_injection_is_not_repeated_by_the_next_turn(work):
    add_session(work.parent / "hermes", "s1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    with serving() as fake:
        ctx = registered(fake.url, work)
        compact(ctx)
        assert eventually(lambda: ctx.injected)
        time.sleep(0.2)
        assert turn(ctx, "s1", "ок") is None


def test_a_prune_event_and_a_repeated_summary_search_and_post_nothing_more(work):
    add_session(work.parent / "hermes", "s1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    with serving() as fake:
        ctx = registered(fake.url, work)
        compact(ctx, kind="prune_tool_results")
        time.sleep(0.3)
        assert fake.requests == []
        compact(ctx)
        assert eventually(lambda: fake.posts("/v1/index/compaction"))
        compact(ctx)
        compact(ctx, kind="micro_summarize")
        time.sleep(0.4)
    assert len(fake.posts("/v1/search")) == 1 and len(fake.posts("/v1/index/compaction")) == 1


def test_a_new_summary_after_a_compaction_is_searched_again(work):
    home = work.parent / "hermes"
    add_session(home, "s1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    with serving() as fake:
        ctx = registered(fake.url, work)
        compact(ctx)
        assert eventually(lambda: len(fake.posts("/v1/search")) == 1)
        add_session(home, "s2", [msg("user", "start")], compaction=COMPACTION.replace("quokka", "ocelot"), ended=False)
        compact(ctx, session="s2")
        assert eventually(lambda: len(fake.posts("/v1/search")) == 2)


def test_without_a_host_redactor_the_post_compaction_query_is_not_sent(work):
    add_session(work.parent / "hermes", "s1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    with serving() as fake:
        ctx = registered(fake.url, work)
        ctx.redact_text = None
        compact(ctx)
        time.sleep(0.4)
    assert fake.posts("/v1/search") == [] and ctx.injected == []


@pytest.mark.parametrize("slow", ["scope", "search"])
def test_one_deadline_covers_scope_and_search_and_a_late_result_is_dropped(work, monkeypatch, slow):
    plugin = register.__globals__  # the namespace the registered hooks run in, whatever sys.modules holds now
    scope, Client = plugin["scope"], plugin["Client"]

    add_session(work.parent / "hermes", "s1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    monkeypatch.setitem(plugin, "COMPACTION_BUDGET", 0.4)
    seen = {}
    real_resolve, real_search = scope.resolve, Client.search

    def slow_resolve(*a, **kw):
        seen["busy"] = kw.get("busy_timeout")
        time.sleep(0.6 if slow == "scope" else 0)
        return real_resolve(*a, **kw)

    def slow_search(self, *a, **kw):
        answer = real_search(self, *a, **kw)
        time.sleep(0.6 if slow == "search" else 0)
        return answer

    monkeypatch.setattr(scope, "resolve", slow_resolve)
    monkeypatch.setattr(Client, "search", slow_search)
    with serving() as fake:
        ctx = registered(fake.url, work)
        compact(ctx)
        time.sleep(1.2)
    assert ctx.injected == [] and seen["busy"] <= 0.4
    assert slow == "search" or fake.posts("/v1/search") == []
