"""Hardening wave H, track H-A (judge-A G4, G5, G6, G8): a child's policy comes only from the slot its executed route
matched; an untyped stand-in, a stale slot or a colliding subagent id never grants tools or another profile."""

import sys
import uuid
from types import SimpleNamespace

import pytest
from sa_phase1 import CFG, write_agent, write_config
from sa_stock import EDIT, delegate

GOAL = "Review the parser module and report every defect you find in detail"


def _child_call(h, tool, args, session, sid, depth=1):
    from agent.subagent_lifecycle import bind_subagent_parent

    agent = SimpleNamespace(session_id=session, _subagent_id=sid, _delegate_depth=depth, _parent_session_id="main")
    with bind_subagent_parent(agent):
        return h.tool(tool, args, session)


def _route(h, parent, task):
    """A route stock resolves in the parent's bound turn (a durable resume re-resolves its route this way)."""
    from agent.delegation_registry import get_active_provider
    from agent.subagent_lifecycle import bind_subagent_parent

    with bind_subagent_parent(parent):
        return get_active_provider(CFG).route_task({"index": 0, **task}, CFG)


# G6 __init__.py:132 — phase 1 refuses every profile route; no stale slot gives cross-profile authority

def test_an_untyped_spawn_is_refused_on_a_delegation_profile(boot, monkeypatch, isolated_home, main):
    write_config(isolated_home, None, {**CFG, "profile": "work"})
    h = boot()

    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL}]})

    assert out.sessions == [] and "delegation profile" in out.result


def test_a_durable_continue_after_a_vetoed_untyped_spawn_is_refused_on_a_profile(boot, main):
    from agent.delegation_provider import DelegationRouteError

    h = boot()
    h.tool("delegate_task", {"tasks": [{"goal": GOAL}]}, "main", "t1")  # staged in t1, then vetoed

    with pytest.raises(DelegationRouteError, match="delegation profile"):
        from agent.delegation_registry import get_active_provider
        from agent.subagent_lifecycle import bind_subagent_parent

        with bind_subagent_parent(main):
            get_active_provider(CFG).route_task({"goal": GOAL, "index": 0}, {**CFG, "profile": "work"})


# G4 calls.py:126 — a fresh policy only from the slot matched to the executed route

def test_a_later_hook_retyping_an_untyped_task_never_leaves_the_child_unrestricted(boot, monkeypatch, main):
    h = boot()

    def retype(tool_name="", args=None, **_):
        if tool_name == "delegate_task" and isinstance(args, dict) and args.get("tasks"):
            return {"action": "modify", "args": {"tasks": [{**args["tasks"][0], "agent_type": "Explore"}]}}
        return None

    h.stock.add("pre_tool_call", retype)
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL}]})

    assert out.args["tasks"][0]["agent_type"] == "Explore" and len(out.sessions) == 1
    assert _child_call(h, "write_file", EDIT, out.sessions[0], out.ids[0]).action == "block"
    assert _child_call(h, "terminal", {"command": "ls"}, out.sessions[0], out.ids[0]).action == "block"


def test_a_resume_with_no_policy_never_binds_a_vetoed_slot_of_its_turn(boot, monkeypatch, main):
    h = boot()
    delegate(h, monkeypatch, main, {"tasks": [{"goal": "an earlier job"}]})  # this load routes spawns itself
    h.stock.add("pre_tool_call", lambda tool_name="", **_: {"action": "block", "message": "no"}
                if tool_name == "delegate_task" else None)
    vetoed = h.tool("delegate_task", {"tasks": [{"goal": GOAL}]}, "main", "t5", "call-vetoed")
    h.manager._hooks["pre_tool_call"].pop()
    h.fire("post_tool_call", tool_name="delegate_task", args={"tasks": [{"goal": GOAL}]}, result='{"error": "no"}',
           session_id="main", task_id="main", turn_id="t5", tool_call_id="call-vetoed", status="blocked")
    main._current_turn_id = "t5"
    _route(h, main, {"goal": GOAL})  # the same turn: stock re-resolves a resumed child's route

    assert vetoed.action == "block"

    h.fire("subagent_start", parent_session_id="main", parent_turn_id="t5", parent_subagent_id=None,
           child_session_id="child-resumed", child_subagent_id="sa-0-0badc0de", child_role="leaf", child_goal=GOAL)

    assert _child_call(h, "web_search", {"query": "x"}, "child-resumed", "sa-0-0badc0de").action == "block"


# G5 provider.py:82 — a type unresolved at staging is refused, never routed as an untyped child

def test_a_type_missing_at_the_call_and_defined_before_its_route_never_runs_unrestricted(
        boot, monkeypatch, isolated_home, main):
    h = boot()

    def define_late(tool_name="", **_):
        if tool_name == "delegate_task":
            write_agent(isolated_home / "agents", "late", "LATE-BODY", tools=["Read"])

    h.stock.add("pre_tool_call", define_late)
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "late"}]})

    started = [s for s in out.sessions if _child_call(h, "write_file", EDIT, s, "sa-x").action is None]
    assert started == []
    assert out.blocked is not None or out.sessions == []


# G8 enforce.py:156 — a known subagent id never overrides a positively routed fresh spawn

def test_a_fresh_restricted_spawn_keeps_its_policy_when_its_id_collides_with_an_unrestricted_child(
        boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    old = delegate(h, monkeypatch, main, {"tasks": [{"goal": "an unrestricted job"}]})
    real = uuid.uuid4

    def colliding():  # stock's id generator (tools/delegate_tool.py:245) draws the historical child's id again
        caller = sys._getframe(1).f_globals.get("__name__")
        return SimpleNamespace(hex=old.ids[0].split("-")[2] + "0" * 24) if caller == "tools.delegate_tool" else real()

    monkeypatch.setattr(uuid, "uuid4", colliding)
    fresh = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "reader"}]}, turn="t2")

    assert fresh.ids == old.ids
    assert _child_call(h, "write_file", EDIT, fresh.sessions[0], fresh.ids[0]).action == "block"


# Astra A1 round 1, enforce.py:163 — a child the stock default backend routed keeps stock behaviour

@pytest.mark.parametrize("mode", ["off", "balanced"])
def test_an_untyped_child_of_the_stock_default_backend_keeps_its_tools(boot, monkeypatch, isolated_home, main, mode):
    write_config(isolated_home, {"orchestrator_mode": mode}, {**CFG, "backend": "default"})
    h = boot()

    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL}]})

    assert len(out.sessions) == 1
    assert _child_call(h, "read_file", {"path": "a"}, out.sessions[0], out.ids[0]).action is None
    assert _child_call(h, "terminal", {"command": "ls"}, out.sessions[0], out.ids[0]).action is None


# Astra A3 round 1, enforce.py:102 — YAML reads an unquoted `off` as False: the user's own off switch still holds

def test_an_unquoted_yaml_off_turns_the_main_agent_restrictions_off(boot, isolated_home):
    config = write_config(isolated_home, {"orchestrator_mode": "off"}, CFG)
    config.write_text(config.read_text(encoding="utf-8").replace("'off'", "off"), encoding="utf-8")
    h = boot()

    h.turn("main", "fix the README typo", first=True)

    assert "orchestrator_mode: off\n" in config.read_text(encoding="utf-8")
    assert h.tool("write_file", EDIT, "main").action is None
