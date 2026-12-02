"""Verifier fix cycle 3 (track A): each child of a batch gets exactly what its own task asked for, even when
stock's best-of-N gives several tasks the same goal (tools/delegate_tool_tasks.py:36-41); a typed agent's
children never get a tool their spawner may not call; agent names are checked at the spawn. Hooks fire in
STOCK order (sa_stock.py)."""

import json

import pytest
from sa_fakes import FakeDelegateRunner
from sa_phase1 import Parent, write_agent
from sa_stock import EDIT, LONG_JSON, LONG_TEXT, SCHEMA, answer_of, delegate, spawn

GOAL = "Review the parser module and report every defect you find in detail"
SHELL = {"command": "rm -rf x"}


def _verdicts(h, session, *calls):
    return [h.tool(tool, args, session).action for tool, args in calls]


# ── REQ-013 / REQ-019: duplicate goals in one batch ─────────────────────────────────────────────


def test_REQ_013__a_typed_and_an_untyped_task_with_one_goal_keep_their_own_tools(boot, monkeypatch, isolated_home,
                                                                                  main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "reader"}, {"goal": GOAL}]})
    reader, untyped = out.sessions

    assert out.index == [0, 1]
    assert h.tool("terminal", SHELL, reader).action == "block"
    assert h.tool("terminal", SHELL, untyped).action != "block"


def test_REQ_013__two_types_with_one_goal_each_keep_their_own_restrictions(boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reviewer", "R", tools=["Read"])
    write_agent(isolated_home / "agents", "secreview", "S", tools=["Read", "Grep"])
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "reviewer"},
                                                    {"goal": GOAL, "agent_type": "secreview"}]})
    calls = (("terminal", SHELL), ("search_files", {"pattern": "x"}), ("read_file", {"path": "a"}))

    assert _verdicts(h, out.sessions[0], *calls) == ["block", "block", None]
    assert _verdicts(h, out.sessions[1], *calls) == ["block", None, None]


def test_REQ_019__only_the_task_with_an_output_schema_keeps_its_answer_when_goals_repeat(boot, monkeypatch, main):
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "output_schema": SCHEMA}, {"goal": GOAL}]})

    assert answer_of(h, out.sessions[0], LONG_JSON) == []
    assert answer_of(h, out.sessions[1], LONG_TEXT)[0].startswith("%s completed: Findings." % out.ids[1])


def test_REQ_018__names_bind_to_their_own_child_when_goals_repeat(boot, monkeypatch, main):
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "name": "alpha"}, {"goal": GOAL, "name": "beta"}]})
    runner = FakeDelegateRunner(monkeypatch)  # the delivery boundary, after stock ran the spawn
    send = h.plugin_tools()["send_message"].handler

    for name in ("alpha", "beta"):
        send({"to": name, "text": "status?"}, session_id="main")

    assert [call["subagent_id"] for call in runner.calls] == out.ids


def test_REQ_016__each_child_of_a_repeated_goal_holds_its_own_provider_slot(boot, monkeypatch, main):
    h = boot()
    delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "model_alias": "gpt"}, {"goal": GOAL, "model_alias": "opus"}]})
    from subagents.limiter import QUEUED, get_limiter

    limiter = get_limiter()
    for provider in ("openai-codex", "claude-subscription-directsdk"):  # one running + three ahead = 4 per provider
        assert limiter.preview(provider, ahead=[provider] * 3) == QUEUED, provider


# ── a typed agent's children never get a tool their spawner may not call ─────────────────────────


def test_typed_child_of_a_restricted_agent_is_capped_at_its_spawners_tools(boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reviewer", "RV", tools=["Read", "Grep", "Task"])
    write_agent(isolated_home / "agents", "developer", "DEV")
    h = boot()
    reviewer = spawn(h, monkeypatch, main, "review", "sa-rv", agent_type="reviewer")
    dev = spawn(h, monkeypatch, Parent(reviewer.session), "write the fix", "sa-dev", agent_type="developer")
    untyped = spawn(h, monkeypatch, Parent(dev.session), "go on", "sa-gg")
    typed = spawn(h, monkeypatch, Parent(dev.session), "go on typed", "sa-ggt", agent_type="developer")
    calls = (("write_file", EDIT), ("terminal", SHELL), ("read_file", {"path": "a"}))

    for child in (dev, untyped, typed):
        assert child.blocked is None
        assert _verdicts(h, child.session, *calls) == ["block", "block", None], child.sid


def test_typed_child_of_a_scoped_shell_agent_keeps_its_spawners_command_scope(boot, monkeypatch, isolated_home,
                                                                              main):
    write_agent(isolated_home / "agents", "gitter", "G", tools=["Read", "Bash(git status:*)", "Task"],
                disallowedTools=["web_search"])
    write_agent(isolated_home / "agents", "developer", "DEV")
    h = boot()
    gitter = spawn(h, monkeypatch, main, "inspect", "sa-git", agent_type="gitter")
    dev = spawn(h, monkeypatch, Parent(gitter.session), "fix", "sa-dev", agent_type="developer")

    assert _verdicts(h, dev.session, ("terminal", {"command": "git status"}), ("terminal", SHELL),
                     ("web_search", {"query": "x"})) == [None, "block", "block"]


# ── agent names are checked at the spawn ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["ev]il", "a b", "", "x" * 65, 'say "hi"', "line\nbreak"])
def test_REQ_018__a_spawn_with_an_invalid_agent_name_is_refused_with_the_rule(boot, monkeypatch, main, name):
    h = boot()
    out = spawn(h, monkeypatch, main, "work", "sa-w", name=name)

    assert out.blocked is not None and "A-Za-z0-9_.-" in out.blocked and "64" in out.blocked


def test_REQ_018__a_valid_agent_name_spawns(boot, monkeypatch, main):
    runner = FakeDelegateRunner(monkeypatch)
    h = boot()
    out = spawn(h, monkeypatch, main, "work", "sa-w", name="lead.dev-1_x")
    reply = json.loads(h.plugin_tools()["send_message"].handler({"to": "lead.dev-1_x", "text": "hi"},
                                                                session_id="main"))

    assert out.blocked is None and reply.get("error") is None
    assert runner.to("sa-w")
