"""Astra review round 2 (track A): the policy a caller runs under is granted only from a positive, verified record.
Ambiguous, missing, unreadable or malformed data binds DENIED (no tools); the user's override needs interactive
ingress pinned to its session and turn."""

from types import SimpleNamespace

import pytest
from sa_phase1 import write_agent
from sa_stock import EDIT, delegate

GOAL = "Review the parser module and report every defect you find in detail"


def _llm(h, text, turn="", platform="cli", sender=""):
    h.fire("pre_llm_call", session_id="main", user_message=text, turn_id=turn,
           conversation_history=[{"role": "user", "content": text}], is_first_turn=False, model="m",
           platform=platform, sender_id=sender)


def _child_call(h, tool, args, session, sid, depth=1):
    """A tool call made inside a running child's own turn (stock binds the child as the active agent)."""
    from agent.subagent_lifecycle import bind_subagent_parent

    agent = SimpleNamespace(session_id=session, _subagent_id=sid, _delegate_depth=depth, _parent_session_id="main")
    with bind_subagent_parent(agent):
        return h.tool(tool, args, session)


def _stop(h, session):
    h.fire("subagent_stop", parent_session_id="main", parent_turn_id="t1", child_session_id=session,
           child_role="leaf", child_summary="done", child_status="completed", tool_call_history=[], duration_ms=5)


@pytest.fixture
def reader(boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "reader", "name": "rdr"}]})
    return h, out.sessions[0], out.ids[0]


# B1 enforce.py:131 — the override only at interactive ingress, pinned to its session and turn

@pytest.mark.parametrize("platform,sender", [("telegram", "u1"), ("webhook", ""), ("", ""), ("cli", "bot:x")])
def test_a_directive_from_a_non_interactive_or_identified_sender_never_lifts(boot, platform, sender):
    h = boot()
    _llm(h, "do it yourself: fix the README", "t1", platform, sender)

    assert h.tool("write_file", EDIT, "main", "t1").action == "block"


def test_a_grant_given_without_a_turn_id_holds_for_the_first_turn_that_uses_it_only(boot):
    h = boot()
    _llm(h, "do it yourself: fix the README")

    verdicts = [h.tool("write_file", EDIT, "main", turn).action for turn in ("t1", "t1", "t2", "")]

    assert verdicts == [None, None, "block", "block"]


# B2 enforce.py:143 — a continued child keeps its own identity; a vetoed slot never binds

def test_a_continued_child_never_takes_the_policy_of_a_vetoed_spawn_with_its_goal(reader):
    h, session, sid = reader
    _stop(h, session)
    h.tool("delegate_task", {"tasks": [{"goal": GOAL}]}, "main", "t2")  # staged, then vetoed: never executed

    h.fire("subagent_start", parent_session_id="main", parent_turn_id="t3", parent_subagent_id=None,
           child_session_id="child-again", child_subagent_id=sid, child_role="leaf", child_goal=GOAL)

    assert h.tool("web_search", {"query": "x"}, "child-again").action == "block"


# B4 children.py:85 + major children.py:49 — missing, unreadable or malformed policy is DENIED

def test_a_resumed_child_with_no_policy_row_runs_with_no_tools(boot):
    h = boot()
    h.fire("subagent_start", parent_session_id="main", parent_turn_id="t7", parent_subagent_id=None,
           child_session_id="child-x", child_subagent_id="sa-0-0badc0de", child_role="leaf", child_goal="carry on")

    assert h.tool("read_file", {"path": "a.py"}, "child-x").action == "block"


def test_an_unreadable_policy_store_binds_a_resumed_child_to_no_tools(reader, boot, monkeypatch):
    import sqlite3

    h, session, sid = reader
    _stop(h, session)
    h = boot()  # a restart: only the store knows the reader's policy

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as m:
        m.setattr("hermes_cli.kanban_db_connect.connect_closing", broken)
        h.fire("subagent_start", parent_session_id="main", parent_turn_id="t7", parent_subagent_id=None,
               child_session_id="child-r", child_subagent_id=sid, child_role="leaf", child_goal="carry on")

    assert h.tool("read_file", {"path": "a.py"}, "child-r").action == "block"


@pytest.mark.parametrize("field,value", [("disallowed", "web_search"), ("tools", "read_file"),
                                         ("may_spawn", "no"), ("scopes", ["git status:*"]), ("commands", None)])
def test_a_policy_field_of_the_wrong_type_is_refused(field, value):
    import json

    from subagents.children import agent_of, policy_of
    from subagents.registry import BUILTINS

    data = json.loads(policy_of(BUILTINS["Explore"]))
    data[field] = value

    with pytest.raises((ValueError, TypeError)):
        agent_of(json.dumps(data))


# B5 __init__.py:95 — after a reload a running child is recovered from its persisted policy, else DENIED

def test_a_running_child_after_a_plugin_reload_keeps_its_restrictions(reader, boot):
    _, session, sid = reader
    h = boot()  # a fresh load: no subagent_start reaches the new caller map

    assert _child_call(h, "web_search", {"query": "x"}, session, sid).action == "block"
    assert _child_call(h, "read_file", {"path": "a.py"}, session, sid).action is None


def test_a_running_child_with_no_known_policy_after_a_reload_runs_with_no_tools(boot):
    h = boot()

    assert _child_call(h, "read_file", {"path": "a.py"}, "child-unknown", "sa-0-12345678").action == "block"


# major enforce.py:189 — only the stock kanban tools are orchestration, not any kanban_ prefix

def test_an_unclassified_tool_named_like_kanban_is_not_exempt_in_strict_mode(boot, isolated_home):
    from sa_phase1 import CFG, write_config

    write_config(isolated_home, {"orchestrator_mode": "strict"}, CFG)
    h = boot()
    h.turn("main", "plan the release", "t1")

    assert h.tool("kanban_shell_exec", {"cmd": "rm -rf /"}, "main").action == "block"
    assert h.tool("kanban_list", {}, "main").action is None


# major calls.py:140 — a supplied call id closes that call only

def test_closing_an_unknown_call_id_never_closes_another_call():
    from subagents.callers import Spawn
    from subagents.calls import Call, Calls, Slot

    calls = Calls()
    calls.stage(Call("main", "t1", "call-a", [Slot(0, {"goal": "g"}, Spawn(None, None, False))], executed=True))

    assert calls.close("main", "call-other") is None
    assert calls.close("main", "call-a") is not None
