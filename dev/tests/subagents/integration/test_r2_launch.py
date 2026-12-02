"""Astra review round 2 (track A): launches through real stock delegate_task (sa_stock.delegate: only the credential
store, the child agent and the batch runner are stubbed). A promoted launch keeps the identity of the call that
asked for it; a child that cannot be tied to its spawn never runs unrestricted."""

from sa_phase1 import write_agent
from sa_stock import delegate

GOAL = "Review the parser module and report every defect you find in detail"


# B3 launch.py:94 — a start that cannot be tied to its spawn never runs unrestricted (the promotion relaunch the
# first round-2 test covered was deleted in part 2: launch.py:264)

def test_a_child_whose_start_matches_no_staged_task_never_runs_unrestricted(boot, isolated_home):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    h.tool("delegate_task", {"tasks": [{"goal": GOAL, "agent_type": "reader"}]}, "main-old", "t1", "call-1")

    h.fire("subagent_start", parent_session_id="main-new", parent_turn_id="t1", parent_subagent_id=None,
           child_session_id="child-x", child_subagent_id="sa-0-1234abcd", child_role="leaf", child_goal=GOAL)

    assert h.tool("terminal", {"command": "ls"}, "child-x").action == "block"


# major __init__.py:44 — a gateway session with no recorded workspace reads no project definitions

def test_a_gateway_session_without_a_workspace_never_reads_the_daemons_cwd(boot, tmp_path, monkeypatch, store):
    import os

    from sa_stock import Main

    write_agent(tmp_path / "project" / ".hermes" / "agents", "daemon-only", "From the daemon's cwd.", tools=["Bash"])
    h = boot()  # boot chdirs into tmp_path/project: the daemon's working directory
    h.manager._cli_ref = None  # a gateway manager; stock's session_cwd is "" for this session
    assert os.getcwd().endswith("project")

    out = delegate(h, monkeypatch, Main("main-gw", store), {"tasks": [{"goal": GOAL, "agent_type": "daemon-only"}]})

    assert out.sessions == [] and "Unknown agent type 'daemon-only'" in out.result


# major __init__.py:109 (part) — a notice the host does not accept is surfaced, never dropped silently

def test_a_notice_the_host_refuses_is_logged_with_its_text(caplog):
    import contextvars
    import logging

    from subagents.launch import Launcher, QueuedLaunch

    asked = []

    def refusing(text, session_key=""):
        asked.append((text, session_key))
        return False  # the host answered: no session accepted it

    launcher = Launcher(None, None, None, inject=refusing)
    item = QueuedLaunch(launch_id="launch-1", owner_session="main", goal=GOAL, label="later",
                        promoted=lambda queued: None, scope=contextvars.copy_context(), session_key="chat-1")
    with caplog.at_level(logging.WARNING, logger="subagents.launch"):
        launcher._tell(item, "[subagents] The queued agent later finished: RESULT-TEXT")

    assert asked == [("[subagents] The queued agent later finished: RESULT-TEXT", "chat-1")]
    assert "RESULT-TEXT" in caplog.text and "no Hermes session accepted it" in caplog.text


# major launch.py:201 — a batch is answered "queued" only when every task queued; refusals keep their index

def test_a_batch_with_a_queued_and_a_refused_task_keeps_the_refusal(boot, monkeypatch, main):
    from subagents.limiter import get_limiter

    h = boot()
    for n in range(4):
        get_limiter().acquire("busy-%d" % n, provider="anthropic")

    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "name": "later"},
                                                    {"goal": GOAL, "agent_type": "no-such-type"}]})

    assert out.sessions == [] and "Unknown agent type 'no-such-type'" in out.result and "launch-" in out.result


# major launch.py:160 — an automatic resume is refused at its route when the limiter is full, never forced

def _resume_route(parent):
    from agent.delegation_registry import get_active_provider
    from agent.subagent_lifecycle import bind_subagent_parent
    from sa_phase1 import CFG

    with bind_subagent_parent(parent):  # stock re-resolves a durable child's route (delegate_tool_continue.py:106)
        return get_active_provider(CFG).route_task({"goal": "carry on"}, CFG)


def test_an_automatic_resume_into_a_full_limiter_is_refused_before_construction(boot):
    import pytest
    from agent.delegation_provider import DelegationRouteError
    from sa_phase1 import Parent
    from subagents.limiter import get_limiter

    boot()
    for n in range(8):
        get_limiter().acquire("busy-%d" % n, provider="busy-%d" % n)

    with pytest.raises(DelegationRouteError, match="limiter is full"):
        _resume_route(Parent("gateway-standin"))


def test_a_continue_that_holds_its_reserved_slot_resumes_through_a_full_limiter(boot):
    from sa_phase1 import Parent
    from subagents.limiter import get_limiter

    h = boot()
    for n in range(7):
        get_limiter().acquire("busy-%d" % n, provider="busy-%d" % n)
    h.tool("delegate_task", {"action": "continue", "subagent_id": "sa-0-0a0a0a0a", "message": "go"}, "main")

    assert isinstance(_resume_route(Parent("main")), dict)  # routed: its own reservation is the slot it uses


# major launch.py:124 — a continue's slot belongs to its call and is given back at that call's result

def _free_count():
    from subagents.limiter import RUNNING, get_limiter

    taken = [n for n in range(9) if get_limiter().acquire("probe-%d" % n, provider="p-%d" % n, wait=False) == RUNNING]
    for n in taken:
        get_limiter().release("probe-%d" % n)
    return len(taken)


def test_a_continue_stock_refused_gives_its_slot_back_at_its_own_result(boot):
    h = boot()
    for args, call in (({"action": "continue", "subagent_id": "sa-0-0a0a0a0a", "message": "go"}, "c-1"),
                       ({"action": "continue", "subagent_id": "sa-0-0a0a0a0a", "message": "again"}, "c-2")):
        h.tool("delegate_task", args, "main", "t1", call)
    assert _free_count() == 6  # two concurrent continues of one target each hold their own slot

    h.fire("transform_tool_result", tool_name="delegate_task", args={}, result='{"error": "no such subagent"}',
           session_id="main", task_id="main", turn_id="t1", tool_call_id="c-1", duration_ms=1)

    assert _free_count() == 7


# major launch.py:160 (rest) — a continue stock cancels before dispatch settles

def test_a_continued_child_stock_cancels_before_dispatch_gives_back_its_slot(boot):
    h = boot()
    h.spawn("main", GOAL, "sa-0-0c0c0c0c", name="alpha")
    h.stop("main", "sa-0-0c0c0c0c")
    h.tool("delegate_task", {"action": "continue", "subagent_id": "sa-0-0c0c0c0c", "message": "go"}, "main", "t2",
           "c-9")
    h.start("main", "sa-0-0c0c0c0c", GOAL, "t2")  # rebuilt, then cancelled at confirm_start: no subagent_stop
    before = _free_count()

    h.fire("transform_tool_result", tool_name="delegate_task", args={}, result='{"error": "cancelled"}',
           session_id="main", task_id="main", turn_id="t2", tool_call_id="c-9", duration_ms=1)

    assert _free_count() == before + 1
