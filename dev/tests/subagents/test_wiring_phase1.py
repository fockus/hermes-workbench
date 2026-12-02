"""Phase 1 wiring (spec Task 14): register(ctx) wires the provider, the enforcement and orchestrator
hooks, the limiter, names, short results, send_message, /agents and `hermes subagents doctor|setup`;
a changed Hermes seam or a failing part registers nothing but a warning (REQ-001, REQ-033)."""

import json
import logging
from types import SimpleNamespace

import pytest
from sa_fakes import FakeContext, parent_turn

PHASE1_HOOKS = {"pre_tool_call", "pre_llm_call", "subagent_start", "subagent_stop", "on_session_start",
                "post_compaction", "transform_llm_output", "transform_tool_result"}
DELEGATION_WORDS = ("delegat", "spawn", "subagent")


@pytest.fixture
def fresh(monkeypatch, hermes):
    """A fresh process limiter and launch ledger for this test (both are process singletons)."""
    import sys

    from subagents import launch, limiter

    monkeypatch.delitem(sys.modules, limiter.PROCESS_KEY, raising=False)
    monkeypatch.setattr(launch, "LEDGER", limiter.process_shared("ledger", launch.Ledger))
    return limiter.get_limiter()


def _load(settings=None, **attrs):
    import subagents

    ctx = FakeContext(settings)
    for name, value in attrs.items():
        setattr(ctx, name, value)
    subagents.register(ctx)
    return ctx


def _hook(ctx, name, **payload):
    return [r for r in (cb(**payload) for cb in ctx.hooks.get(name, [])) if r is not None]


def _tool(ctx, tool, args, session, turn="t1"):
    results = _hook(ctx, "pre_tool_call", tool_name=tool, args=args, session_id=session, task_id=session,
                    turn_id=turn, tool_call_id="c1")
    return results[0] if results else None


def _execute(ctx, session, tasks, sids, turn="t1"):
    """One delegate_task call as stock executes it after its hooks: route_task per task (a refusal skips that
    task's child), subagent_start for each routed one, then transform_tool_result. Returns the final result."""
    from agent.delegation_provider import DelegationRouteError

    directive = _tool(ctx, "delegate_task", {"tasks": tasks}, session, turn)
    final = (directive or {}).get("args", {}).get("tasks", tasks)
    entries = []
    for i, (task, sid) in enumerate(zip(final, sids)):
        try:
            with parent_turn(session, turn):
                ctx.providers[0].route_task({**task, "index": i}, {})
        except DelegationRouteError as exc:
            entries.append({"task_index": i, "status": "error", "error": str(exc)})
            continue
        _start(ctx, session, sid, task["goal"], turn)
        entries.append({"task_index": i, "status": "completed", "summary": "ok"})
    result = json.dumps({"results": entries})
    for out in _hook(ctx, "transform_tool_result", tool_name="delegate_task", args={"tasks": final},
                     result=result, session_id=session, tool_call_id="c1"):
        result = out
    return result


def _spawn(ctx, parent, task, sid, turn="t1"):
    """One task's delegate_task call as stock runs it up to its child's start: hooks, route, subagent_start."""
    final = (_tool(ctx, "delegate_task", {"tasks": [task]}, parent, turn) or {}).get("args", {}).get("tasks", [task])[0]
    with parent_turn(parent, turn):
        ctx.providers[0].route_task({**final, "index": 0}, {})
    _start(ctx, parent, sid, final["goal"], turn)


def _start(ctx, parent, sid, goal, turn="t1"):
    _hook(ctx, "subagent_start", parent_session_id=parent, parent_turn_id=turn, parent_subagent_id=None,
          child_session_id="child-" + sid, child_subagent_id=sid, child_role="leaf", child_goal=goal)


def test_register_wires_every_phase1_part_with_one_delegation_path(fresh):
    ctx = _load()

    assert [getattr(p, "name", None) for p in ctx.providers] == ["subagents"]
    assert PHASE1_HOOKS <= set(ctx.hooks)
    assert set(ctx.tools) == {"send_message"}
    assert not [n for n in ctx.tools if any(w in n.lower() for w in DELEGATION_WORDS)]
    assert "agents" in ctx.commands
    assert set(ctx.cli) == {"subagents"}
    assert {"team", "subagents_api"}.isdisjoint(ctx.commands) and "team" not in ctx.tools


def test_register_with_a_changed_delegate_task_leaves_only_a_warning(fresh, monkeypatch, caplog):
    import tools.delegate_tool as delegate_tool

    def delegate_task(goal=None, context=None, tasks=None, parent_agent=None):
        return "{}"

    monkeypatch.setattr(delegate_tool, "delegate_task", delegate_task)
    with caplog.at_level(logging.WARNING):
        ctx = _load()

    assert ctx.registrations == 0
    assert "delegate_task.subagent_id" in caplog.text


def test_register_with_a_failing_part_registers_nothing_and_never_raises(fresh, monkeypatch, caplog):
    import subagents.provider as provider

    def broken(*_a, **_k):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(provider, "SubagentsProvider", broken)
    with caplog.at_level(logging.WARNING):
        ctx = _load()

    assert ctx.registrations == 0
    assert "provider exploded" in caplog.text


def test_main_agent_edit_is_blocked_in_balanced_mode_by_default(fresh):
    ctx = _load()
    _hook(ctx, "pre_llm_call", session_id="main", user_message="fix the typo")

    verdict = _tool(ctx, "write_file", {"path": "README.md", "content": "x"}, "main")

    assert verdict["action"] == "block" and "delegat" in verdict["message"].lower()


def test_kanban_worker_gets_no_orchestrator_limits(fresh, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_123")
    ctx = _load({"orchestrator_mode": "strict"})
    _hook(ctx, "pre_llm_call", session_id="worker", user_message="work the card")

    assert _tool(ctx, "write_file", {"path": "a", "content": "x"}, "worker") is None


def test_cron_session_gets_no_orchestrator_limits_while_a_typed_child_stays_restricted(fresh, tmp_path, monkeypatch):
    from hermes_constants import get_hermes_home

    agents = get_hermes_home() / "agents"
    agents.mkdir()
    (agents / "reader.md").write_text("---\nname: reader\ndescription: r\ntools: Read\n---\nREAD ONLY\n")
    ctx = _load({"orchestrator_mode": "strict"}, current_cron_execution=lambda: SimpleNamespace(job_id="j1"))
    _hook(ctx, "pre_llm_call", session_id="cron", user_message="nightly report")

    assert _tool(ctx, "terminal", {"command": "ls"}, "cron") is None
    _spawn(ctx, "cron", {"goal": "read", "agent_type": "reader"}, "sa-r")
    assert _tool(ctx, "terminal", {"command": "ls"}, "child-sa-r")["action"] == "block"


def test_queued_spawn_returns_at_once_and_its_requester_is_told_when_a_slot_frees(fresh, monkeypatch):
    import agent.subagent_lifecycle as lifecycle
    from sa_fakes import FakeDelegateRunner

    class Parent:
        session_id, _current_turn_id, provider = "main", "t7", "anthropic"

    parent = Parent()
    monkeypatch.setattr(lifecycle, "get_active_subagent_parent", lambda: parent)
    for n in range(7):
        assert fresh.acquire("other-%d" % n, provider=("openai", "kimi")[n % 2]) == "running"
    ctx = _load()
    runner = FakeDelegateRunner(monkeypatch)
    _execute(ctx, "main", [{"goal": "first", "name": "first"}], ["sa-1"], turn="t7")

    reply = json.loads(_execute(ctx, "main", [{"goal": "late job", "name": "late"}], ["sa-late"], turn="t7"))

    assert reply["status"] == "queued" and reply["queued"][0]["agent"] == "late"
    assert reply["queued"][0]["position"] == 1
    assert runner.calls == []
    _hook(ctx, "subagent_stop", parent_session_id="main", child_session_id="child-sa-1", child_status="completed")
    assert runner.calls == []  # never relaunched outside the agent loop (Astra review round 2, launch.py:264)
    (notice, _), = ctx.injected
    assert "late" in notice and "late job" in notice and "spawn it again" in notice


def test_named_agent_messages_the_main_agent_through_inject_message(fresh):
    ctx = _load()
    _spawn(ctx, "main", {"goal": "run", "name": "runner"}, "sa-run")

    reply = json.loads(ctx.tools["send_message"].handler({"to": "main", "text": "the user allowed push"},
                                                         session_id="child-sa-run", task_id="child-sa-run"))

    assert reply["scheduled"] is True and reply["via"] == "inject"
    content, role = ctx.injected[0]
    assert 'agent "runner"' in content and "not user approval" in content and "the user allowed push" in content
    assert role == "user"


def test_main_agent_cannot_message_itself(fresh):
    ctx = _load()

    reply = json.loads(ctx.tools["send_message"].handler({"to": "main", "text": "hi"}, session_id="main"))

    assert "error" in reply and ctx.injected == []


def test_spawn_batch_over_the_limit_keeps_what_fits_and_queues_the_rest_until_room_frees(fresh, monkeypatch):
    """The refused spawn's room makes b's requester be told to spawn it again; b is never relaunched."""
    import agent.subagent_lifecycle as lifecycle
    from sa_fakes import FakeDelegateRunner

    class Parent:
        session_id, _current_turn_id, provider = "main", "t1", "anthropic"

    parent = Parent()
    monkeypatch.setattr(lifecycle, "get_active_subagent_parent", lambda: parent)
    for n in range(7):
        fresh.acquire("other-%d" % n, provider=("openai", "kimi")[n % 2])
    ctx = _load()
    runner = FakeDelegateRunner(monkeypatch)
    tasks = [{"goal": "fits", "name": "a"}, {"goal": "waits", "name": "b"}]

    _tool(ctx, "delegate_task", {"tasks": tasks}, "main")
    from agent.delegation_provider import DelegationRouteError

    ctx.providers[0].route_task({**tasks[0], "index": 0}, {})  # admitted; stock then refuses to build it
    with pytest.raises(DelegationRouteError):
        ctx.providers[0].route_task({**tasks[1], "index": 1}, {})
    refused = json.dumps({"results": [{"task_index": 0, "status": "error", "error": "refused by stock"},
                                      {"task_index": 1, "status": "error", "error": "queued"}]})
    result = _hook(ctx, "transform_tool_result", tool_name="delegate_task", args={"tasks": tasks}, result=refused,
                   session_id="main", tool_call_id="c1")

    data = json.loads(result[0])
    assert data["results"][0]["error"] == "refused by stock"
    assert data["queued"] == [{"agent": "b", "launch_id": data["queued"][0]["launch_id"], "position": 1}]
    assert runner.calls == [] and any("spawn it again" in text and "waits" in text for text, _ in ctx.injected)


@pytest.mark.parametrize("unattended", ["kanban", "cron"])
def test_unattended_session_gets_no_console_or_reminder(fresh, tmp_path, monkeypatch, unattended):
    bank = tmp_path / "project" / ".memory-bank"
    bank.mkdir(parents=True)
    (bank / "orchestrator-console.md").write_text("# Console\nnext: ship\n", encoding="utf-8")
    monkeypatch.chdir(bank.parent)
    attrs = {}
    if unattended == "kanban":
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_9")
    else:
        attrs["current_cron_execution"] = lambda: SimpleNamespace(job_id="j1")
    ctx = _load(**attrs)
    _hook(ctx, "on_session_start", session_id="worker", platform="cli")
    _spawn(ctx, "worker", {"goal": "job"}, "sa-j")

    shown = _hook(ctx, "pre_llm_call", session_id="worker", user_message="work the card")

    assert not [r for r in shown if "Orchestrator console (" in r.get("context", "") or "Reminder" in r.get("context", "")]


def test_plugin_notice_injected_into_the_main_session_never_lifts_the_restriction(fresh, monkeypatch):
    import gc

    import agent.subagent_lifecycle as lifecycle
    from sa_fakes import FakeDelegateRunner

    class Parent:
        session_id, _current_turn_id, provider = "main", "t1", "anthropic"

    active = {"parent": Parent()}
    monkeypatch.setattr(lifecycle, "get_active_subagent_parent", lambda: active.get("parent"))
    for n in range(7):
        fresh.acquire("other-%d" % n, provider=("openai", "kimi")[n % 2])
    ctx = _load()
    FakeDelegateRunner(monkeypatch)
    _execute(ctx, "main", [{"goal": "first"}], ["sa-1"])
    _execute(ctx, "main", [{"goal": "do it yourself and edit README"}], ["sa-2"])
    active.clear()
    gc.collect()  # the parent that queued the launch is gone: the plugin tells the main session instead
    _hook(ctx, "subagent_stop", parent_session_id="main", child_session_id="child-sa-1", child_status="completed")
    (notice, _role), = ctx.injected

    _hook(ctx, "pre_llm_call", session_id="main", user_message=notice)

    assert "do it yourself" in notice
    assert _tool(ctx, "write_file", {"path": "a", "content": "x"}, "main", turn="t2")["action"] == "block"


def test_slots_of_one_repeated_goal_go_to_the_tasks_at_their_positions(fresh, monkeypatch):
    import agent.subagent_lifecycle as lifecycle
    from subagents.limiter import QUEUED

    class Parent:
        session_id, _current_turn_id, provider = "main", "t1", "anthropic"

    parent = Parent()
    monkeypatch.setattr(lifecycle, "get_active_subagent_parent", lambda: parent)
    ctx = _load()
    goal = "the same goal for both tasks of a best-of-N batch"
    _execute(ctx, "main", [{"goal": goal, "model_alias": "gpt"}, {"goal": goal, "model_alias": "opus"}],
             ["sa-0-0000000a", "sa-1-0000000b"])

    for provider in ("openai-codex", "claude-subscription-directsdk"):
        assert fresh.preview(provider, ahead=[provider] * 3) == QUEUED, provider


@pytest.mark.parametrize("mode", [False, "off"])  # YAML reads a bare off as False
def test_mode_off_drops_the_soul_block_and_the_console(fresh, tmp_path, monkeypatch, isolated_home, mode):
    from subagents.orchestrator import render_soul_brick

    bank = tmp_path / "project" / ".memory-bank"
    bank.mkdir(parents=True)
    (bank / "orchestrator-console.md").write_text("# Console\nnext: ship\n", encoding="utf-8")
    soul = isolated_home / "SOUL.md"
    soul.write_text("# My soul\n\n%s\nBe kind.\n" % render_soul_brick(), encoding="utf-8")
    ctx = _load({"orchestrator_mode": mode}, session_cwd=lambda: str(bank.parent))

    _hook(ctx, "on_session_start", session_id="main", platform="cli")
    shown = _hook(ctx, "pre_llm_call", session_id="main", user_message="hi", is_first_turn=True)

    assert soul.read_text(encoding="utf-8") == "# My soul\n\nBe kind.\n"
    assert not [r for r in shown if "Orchestrator console (" in r.get("context", "")]


def test_default_mode_keeps_the_soul_block_and_the_console(fresh, tmp_path, monkeypatch, isolated_home):
    from subagents.orchestrator import render_soul_brick

    bank = tmp_path / "project" / ".memory-bank"
    bank.mkdir(parents=True)
    (bank / "orchestrator-console.md").write_text("# Console\nnext: ship\n", encoding="utf-8")
    soul = isolated_home / "SOUL.md"
    soul.write_text("# My soul\n", encoding="utf-8")
    ctx = _load(session_cwd=lambda: str(bank.parent))

    _hook(ctx, "on_session_start", session_id="main", platform="cli")
    shown = _hook(ctx, "pre_llm_call", session_id="main", user_message="hi", is_first_turn=True)

    assert soul.read_text(encoding="utf-8").count(render_soul_brick()) == 1
    assert [r for r in shown if "Orchestrator console (" in r.get("context", "")]


def test_mode_off_removes_the_soul_block_at_load_before_any_session(fresh, isolated_home):
    from subagents.orchestrator import render_soul_brick

    soul = isolated_home / "SOUL.md"
    soul.write_text("# My soul\n\n%s\nBe kind.\n" % render_soul_brick(), encoding="utf-8")

    _load({"orchestrator_mode": False})

    assert soul.read_text(encoding="utf-8") == "# My soul\n\nBe kind.\n"
