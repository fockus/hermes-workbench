"""Astra review round 1 (track A, callers.py:136): after a process restart stock continue rebuilds a subagent under
its original id without a fresh spawn. The plugin persists each managed child's effective policy, inherited Bash
scopes and identity in its own kanban.db table and restores them before the first resumed tool call; a managed
child whose policy is missing runs with no tools (fail closed)."""

import pytest
from sa_phase1 import kanban_rows, write_agent
from sa_stock import delegate

GOAL = "Review the parser module and report every defect you find in detail"


def _resume(h, sid, session="child-resumed"):
    """Stock continue after the restart (tools/delegate_tool_continue.py): the child rebuilt under its own id."""
    h.fire("subagent_start", parent_session_id="main", parent_turn_id="t7", parent_subagent_id=None,
           child_session_id=session, child_subagent_id=sid, child_role="leaf", child_goal="carry on")
    return session


def _stop(h, session):
    h.fire("subagent_stop", parent_session_id="main", parent_turn_id="t7", child_session_id=session,
           child_role="leaf", child_summary="done", child_status="completed", tool_call_history=[], duration_ms=5)


@pytest.fixture
def reader_then_restart(boot, monkeypatch, isolated_home, main):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read", "Bash(git status:*)"])
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "reader", "name": "rdr"}]})
    _stop(h, out.sessions[0])
    return boot(), out.ids[0]


def test_a_resumed_typed_child_keeps_its_restrictions_and_name_after_a_restart(reader_then_restart):
    h, sid = reader_then_restart

    session = _resume(h, sid)
    verdicts = [h.tool(tool, args, session).action for tool, args in (
        ("read_file", {"path": "a.py"}), ("web_search", {"query": "x"}),
        ("terminal", {"command": "git status"}), ("terminal", {"command": "git push"}))]
    _stop(h, session)

    assert verdicts == [None, "block", None, "block"]
    assert ("rdr", sid, "idle") in kanban_rows("names")


def test_a_managed_child_whose_policy_is_missing_runs_with_no_tools(reader_then_restart):
    from hermes_cli.kanban_db_connect import connect_closing

    h, sid = reader_then_restart
    with connect_closing() as conn:
        conn.execute("DELETE FROM subagents_children WHERE subagent_id = ?", (sid,))
        conn.commit()

    session = _resume(h, sid)

    assert h.tool("read_file", {"path": "a.py"}, session).action == "block"


def test_a_resumed_child_of_a_typed_lead_keeps_the_inherited_scope(boot, monkeypatch, isolated_home, main):
    from agent.subagent_lifecycle import bind_subagent_parent
    from sa_stock import Main

    write_agent(isolated_home / "agents", "lead", "L", tools=["Read", "Task", "Bash(git:*)"])
    write_agent(isolated_home / "agents", "runner", "W", tools=["Read", "Bash"])
    h = boot()
    lead = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "lead"}]})
    lead_agent = Main(lead.sessions[0], main._session_db.db_path)
    with bind_subagent_parent(lead_agent):
        work = delegate(h, monkeypatch, lead_agent, {"tasks": [{"goal": GOAL, "agent_type": "runner"}]})
    _stop(h, work.sessions[0])
    h = boot()

    h.fire("subagent_start", parent_session_id=lead.sessions[0], parent_turn_id="t7", parent_subagent_id=None,
           child_session_id="child-resumed", child_subagent_id=work.ids[0], child_role="leaf", child_goal="more")

    assert h.tool("terminal", {"command": "rm -rf build"}, "child-resumed").action == "block"
    assert h.tool("terminal", {"command": "git status"}, "child-resumed").action is None
