"""Astra review round 1 (track A): every task of a delegate_task call keeps exactly its own policy, schema, name
and provider slot by its final stock position, whatever stock skips; nothing is queued for a call the host never
authorized; stock's action normalization is followed. Each spawn runs through real stock delegate_task
(sa_stock.delegate: only the child agent and the batch runner are stubbed)."""

import json

from sa_fakes import FakeDelegateRunner
from sa_phase1 import write_agent
from sa_stock import delegate

GOAL = "Review the parser module and report every defect you find in detail"
SHELL = {"command": "rm -rf x"}
READ = {"path": "a"}


def _fill(provider, n=4):
    from subagents.limiter import get_limiter

    for i in range(n):
        assert get_limiter().acquire("busy-%s-%d" % (provider, i), provider=provider) == "running"


def _queued():
    from subagents.launch import LEDGER
    from subagents.limiter import get_limiter

    return list(LEDGER.queued), [launch.agent_id for launch in get_limiter()._queue]


# ── enforce.py:208 — a refused or queued sibling never shifts a policy onto another child ─────────


def test_a_refused_route_sibling_never_hands_its_record_to_the_next_child(boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "nosuchtype"},
                                                    {"goal": GOAL, "agent_type": "reader"}]})

    assert out.index == [1]
    assert [h.tool(t, a, out.sessions[0]).action for t, a in (("terminal", SHELL), ("read_file", READ))] == [
        "block", None]


def test_a_queued_sibling_keeps_its_record_with_its_launch(boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    _fill("openai-codex")
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "model_alias": "gpt", "name": "plain"},
                                                    {"goal": GOAL, "model_alias": "opus", "agent_type": "reader",
                                                     "name": "kept"}]})
    from subagents.launch import LEDGER

    (launch,) = LEDGER.queued.values()
    assert out.index == [1]
    assert h.tool("terminal", SHELL, out.sessions[0]).action == "block"
    assert launch.label == "plain"
    assert json.loads(out.result)["queued"][0]["agent"] == "plain"


def test_a_start_that_matches_no_single_task_runs_with_no_tools(boot, isolated_home, main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    h.tool("delegate_task", {"tasks": [{"goal": GOAL, "agent_type": "reader"}, {"goal": GOAL}]}, "main")
    h.start("main", "odd-id", GOAL)  # a subagent id without stock's task index: which task is unknown

    assert h.tool("read_file", READ, "child-odd-id").action == "block"
    assert h.tool("terminal", SHELL, "child-odd-id").action == "block"


def test_a_routed_policy_is_never_evicted_by_many_vetoed_spawns(boot, isolated_home, main):
    from agent.subagent_lifecycle import bind_subagent_parent

    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    h.tool("delegate_task", {"tasks": [{"goal": GOAL, "agent_type": "reader"}]}, "main")
    with bind_subagent_parent(main):
        h.route({"goal": GOAL, "agent_type": "reader", "context": "R", "index": 0})  # stock executes it
    for n in range(600):  # spawns another hook vetoed: they never execute
        h.tool("delegate_task", {"tasks": [{"goal": "other %d" % n}]}, "other-%d" % n)
    h.start("main", "sa-0-0000abcd", GOAL)

    assert h.tool("terminal", SHELL, "child-sa-0-0000abcd").action == "block"


# ── launch.py:150 — queued work only for an authorized call, relaunched through the hooks ────────


def _veto(h):
    def veto(tool_name="", **_):
        return {"action": "block", "message": "vetoed by policy"} if tool_name == "delegate_task" else None

    h.stock.add("pre_tool_call", veto)


def test_a_vetoed_spawn_leaves_no_executable_queue_entry(boot, monkeypatch, main):
    h = boot()
    _fill("openai-codex")
    _veto(h)
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "model_alias": "gpt"}]})

    assert out.blocked == "vetoed by policy"
    assert _queued() == ([], [])


def test_a_declined_approval_leaves_no_executable_queue_entry(boot, monkeypatch, main):
    from hermes_cli.plugins import _dispatch_pre_tool_call_hooks

    h = boot()
    _fill("openai-codex")
    h.stock.add("pre_tool_call", lambda tool_name="", **_: {"action": "approve", "message": "confirm the spawn"})
    monkeypatch.setattr("hermes_cli.plugins._resolve_block_from_details", lambda details, *a, **kw: "declined")
    blocked, _ = _dispatch_pre_tool_call_hooks("delegate_task", {"tasks": [{"goal": GOAL, "model_alias": "gpt"}]},
                                               session_id="main", turn_id="t1", tool_call_id="c1")

    assert blocked == "declined"
    assert _queued() == ([], [])


def test_a_promoted_launch_is_never_redispatched_and_its_requester_is_told(boot, monkeypatch, main):
    h = boot()
    _fill("openai-codex", 3)
    first = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "model_alias": "gpt"}]})
    delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL + " later", "model_alias": "gpt", "name": "late"}]})
    _veto(h)
    runner = FakeDelegateRunner(monkeypatch)
    h.fire("subagent_stop", parent_session_id="main", parent_turn_id="t1", child_session_id=first.sessions[0],
           child_role="leaf", child_summary="done", child_status="completed", tool_call_history=[], duration_ms=5)

    assert runner.calls == []  # round 2 (launch.py:264): the requester spawns it again, authorized like any spawn
    assert any("late" in text and "spawn it again" in text for text in h.cli.injected())
    assert _queued() == ([], [])


# ── enforce.py:188 — a stock-accepted action spelling is a spawn like any other ────────────────────


def test_a_spawn_spelled_like_stock_accepts_it_keeps_its_restrictions(boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    out = delegate(h, monkeypatch, main, {"action": " Spawn ", "tasks": [{"goal": GOAL, "agent_type": "reader"}]})

    assert out.args["tasks"][0]["context"] == "R"
    assert h.tool("terminal", SHELL, out.sessions[0]).action == "block"


def test_a_continue_spelled_like_stock_accepts_it_reaches_the_named_agent(boot, monkeypatch, main):
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "name": "alpha"}]})

    directive = h.tool("delegate_task", {"action": " Continue ", "subagent_id": "alpha", "message": "go on"}, "main")

    assert (directive.modified_args or {}).get("subagent_id") == out.ids[0]


def test_a_typed_childs_spawn_on_another_profiles_route_is_refused(boot, monkeypatch, isolated_home, main):
    import pytest
    from agent.delegation_provider import DelegationRouteError
    from agent.delegation_registry import get_active_provider
    from agent.subagent_lifecycle import bind_subagent_parent
    from sa_phase1 import CFG, Parent

    write_agent(isolated_home / "agents", "lead", "L", tools=["Read", "Task"])
    h = boot()
    lead = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "lead"}]})

    with bind_subagent_parent(Parent(lead.sessions[0])), pytest.raises(DelegationRouteError, match="profile 'work'"):
        get_active_provider(CFG).route_task({"goal": "more", "index": 0}, {**CFG, "profile": "work"})


def test_a_child_compacted_into_a_new_session_keeps_its_policy_and_releases_its_slot(boot, monkeypatch, isolated_home,
                                                                                       main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    from subagents.limiter import get_limiter  # this process's limiter (boot() reloads the plugin)

    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "reader", "name": "rdr"}]})
    old, new = out.sessions[0], out.sessions[0] + "-tip"
    h.fire("post_compaction", session_id=new, old_session_id=old, kind="rotate", reason="context")
    denied = h.tool("web_search", {"query": "x"}, new).action  # the main agent may; a reader child may not
    running = dict(get_limiter()._running)
    h.fire("subagent_stop", parent_session_id="main", parent_turn_id="t1", child_session_id=new, child_role="leaf",
           child_summary="done", child_status="completed", tool_call_history=[], duration_ms=5)

    from sa_phase1 import kanban_rows

    assert denied == "block"
    assert len(running) == 1 and get_limiter()._running == {}
    assert ("rdr", out.ids[0], "idle") in kanban_rows("names")
