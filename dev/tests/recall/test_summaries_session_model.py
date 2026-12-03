"""hermes-recall session summaries run on the session's own model at reasoning effort low (AGR-099): any main
model is summarised once, a route that could leave it sends nothing, a failed call or a foreign answer indexes
nothing. Only ``ctx.llm`` is faked; ``summarize_session`` and ``state_db`` are real."""

# ruff: noqa: F401, F811 -- fixtures imported from rc_summary_fakes are used by name

import sys

import pytest
from rc_plugin_fakes import serving
from rc_summary_fakes import ANSWER, MAIN, TASK_BLOCK, finalize, home, main_route, registered
from rc_trigger_fakes import COMPACTION, eventually, fire
from rc_world import add_session, msg

from recall.plugin import summaries
from recall.plugin.client import Client

REAL_HOST_ROUTE = summaries._host_route  # before the autouse fixture replaces it


def summarise(home, route=None, monkeypatch=None, **ctx_args):
    """One finalize of a session with a hello transcript on a served fake service; returns (ctx, fake)."""
    add_session(home, "s-1", [msg("user", "hello there"), msg("assistant", "hi")])
    if route:
        monkeypatch.setattr(summaries, "_host_route", lambda: route)
    with serving() as fake:
        ctx = registered(fake.url, home)
        for name, value in ctx_args.items():
            setattr(ctx, name, value)
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    return ctx, fake


def test_the_task_defaults_hold_effort_low_and_no_provider_or_model(home):
    with serving() as fake:
        ctx = registered(fake.url, home)
    defaults = ctx.aux_tasks[summaries.AUX_TASK]["defaults"]
    assert defaults["reasoning_effort"] == "low" and defaults["provider"] in ("", "auto") and not defaults["model"]
    assert not defaults.get("fallback_chain")


@pytest.mark.parametrize("main", [("anthropic", "claude-main-5"), ("openai-codex", "gpt-6-sol"), ("custom", "Mine")])
def test_a_main_model_of_any_name_is_summarised_once(home, monkeypatch, main):
    ctx, fake = summarise(home, (TASK_BLOCK, main), monkeypatch, answered_by=main)
    assert len(ctx.llm.calls) == 1 and fake.posts("/v1/index/session-end")[0]["body"]["summary"] == ANSWER


@pytest.mark.parametrize("block", [
    {"provider": "auto"}, {"provider": MAIN[0]}, {"model": MAIN[1]}, {"provider": MAIN[0], "model": MAIN[1]},
])
def test_a_task_block_that_names_the_main_model_or_auto_is_summarised(home, monkeypatch, block):
    ctx, fake = summarise(home, ({**TASK_BLOCK, **block}, MAIN), monkeypatch)
    assert len(ctx.llm.calls) == 1 and fake.posts("/v1/index/session-end")


def test_the_call_names_the_main_provider_and_model_so_the_host_has_no_auto_fallback(home):
    ctx, fake = summarise(home)
    (call,) = ctx.llm.calls
    assert (call["provider"], call["model"]) == MAIN and call["task"] == summaries.AUX_TASK


def test_a_host_complete_that_takes_no_provider_or_model_sends_nothing(home):
    add_session(home, "s-1", [msg("user", "hello there")])
    sent = []

    def complete(messages, *, task=None, purpose=None, timeout=None):
        sent.append(messages)

    with serving() as fake:
        ctx = registered(fake.url, home)
        ctx.llm.complete = complete
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert sent == [] and fake.requests == []


def test_the_provider_is_compared_the_same_way_before_and_after_the_call(home, monkeypatch):
    main = ("Anthropic", "claude-main-5")
    ctx, fake = summarise(home, (TASK_BLOCK, main), monkeypatch, answered_by=("anthropic", main[1]))
    assert len(ctx.llm.calls) == 1 and fake.posts("/v1/index/session-end")


def test_a_call_that_raises_indexes_nothing_and_asks_no_other_model(home):
    def broken(*a, **kw):
        raise RuntimeError("provider down")

    add_session(home, "s-1", [msg("user", "hello there")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        ctx.llm.complete = broken
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")  # a later finalize may retry
    assert fake.requests == []


@pytest.mark.parametrize("answered_by", [("openrouter", MAIN[1]), (MAIN[0], "other-model"), ("", ""), (MAIN[0], "")])
def test_a_result_from_another_provider_or_model_is_dropped(home, answered_by):
    ctx, fake = summarise(home, answered_by=answered_by)
    assert len(ctx.llm.calls) == 1 and fake.requests == []


def test_a_dropped_result_leaves_the_session_open_for_a_later_summary(home):
    add_session(home, "s-1", [msg("user", "hello there")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        ctx.answered_by = ("openrouter", "x")
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
        ctx.answered_by = MAIN
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert [r["body"]["summary"] for r in fake.posts("/v1/index/session-end")] == [ANSWER]


def test_the_route_check_reads_an_unreadable_host_as_not_main(home, monkeypatch):
    monkeypatch.setattr(summaries, "_host_route", lambda: (_ for _ in ()).throw(RuntimeError("no config")))
    with serving() as fake:
        assert summaries.route_is_main(registered(fake.url, home)) is False


def test_a_compaction_summary_is_posted_redacted_whatever_the_route(home, monkeypatch):
    add_session(home, "s-1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    monkeypatch.setattr(summaries, "_host_route", lambda: ({"provider": "deepseek"}, MAIN))
    with serving() as fake:
        ctx = registered(fake.url, home)
        fire(ctx, "post_compaction", session_id="s-1", kind="summarize")
        eventually(lambda: fake.posts("/v1/index/compaction"))
    assert ctx.llm.calls == []


def test_the_host_route_is_read_from_the_hermes_config_and_is_the_main_model(home):
    (home / "config.yaml").write_text("model:\n  provider: anthropic\n  default: claude-main-5\n"
                                      "auxiliary:\n  recall_summary:\n    reasoning_effort: low\n")
    block, main = REAL_HOST_ROUTE()
    assert block["reasoning_effort"] == "low" and main == MAIN


def test_a_host_without_plugin_llm_has_no_route_to_check(home, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent.plugin_llm", None)
    assert summaries.route_is_main(object()) is True


def test_a_session_without_a_compaction_summary_posts_nothing(home):
    add_session(home, "s-1", [msg("user", "start")])
    with serving() as fake:
        summaries.post_compaction_summary(registered(fake.url, home), Client(fake.url), "default", home, "s-1")
    assert fake.requests == []
