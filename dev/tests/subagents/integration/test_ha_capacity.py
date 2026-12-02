"""Capacity (judge-A G12 limiter.py:162 / launch.py:133; AGR-022): slots never leak, unknown-provider leases count
everywhere, and stock's unrefusable over-cap resume is logged while the child keeps its own policy."""

from sa_phase1 import write_agent
from sa_stock import delegate

GOAL = "Review the parser module and report every defect you find in detail"


def _free():
    from subagents.limiter import RUNNING, get_limiter

    lim = get_limiter()
    return sum(1 for n in range(lim.max_running) if lim.preview("p-%d" % n, ahead=["x"] * n) == RUNNING)


# G12 limiter.py:162 — leases on an unknown provider count against every candidate provider

def test_unknown_provider_leases_count_against_a_known_provider(hermes, isolated_home):
    from subagents.kanban_store import KanbanStore
    from subagents.limiter import Limiter

    lim = Limiter(KanbanStore(), max_running=16, per_provider=4)
    for n in range(8):
        lim.acquire("unknown-%d" % n, provider=None)

    assert lim.acquire("known", provider="anthropic") == "queued"


# G12 launch.py:133 — a continue stock blocked frees its reserved slot at once, with no further user turn

def test_a_blocked_continue_frees_its_slot_without_another_turn(boot):
    h = boot()
    h.stock.add("pre_tool_call", lambda tool_name="", **_: {"action": "block", "message": "vetoed"}
                if tool_name == "delegate_task" else None)
    args = {"action": "continue", "subagent_id": "sa-0-0a0a0a0a", "message": "go on"}

    assert h.tool("delegate_task", args, "main", "t1", "call-c").action == "block"
    h.fire("post_tool_call", tool_name="delegate_task", args=args, result='{"error": "vetoed"}', session_id="main",
           task_id="main", turn_id="t1", tool_call_id="call-c", status="blocked")

    assert _free() == 8


# AGR-022 — an over-cap automatic resume keeps its own policy; the overshoot is logged, never punished

def test_an_over_cap_resume_keeps_its_own_policy_and_the_overshoot_is_logged(boot, monkeypatch, isolated_home, main,
                                                                            caplog):
    write_agent(isolated_home / "agents", "reader", "R", tools=["Read"])
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "agent_type": "reader"}]})
    sid = out.ids[0]
    h.fire("subagent_stop", parent_session_id="main", parent_turn_id="t1", child_session_id=out.sessions[0],
           child_role="leaf", child_summary="done", child_status="completed", tool_call_history=[], duration_ms=5)
    from subagents.limiter import get_limiter

    for n in range(8):
        get_limiter().acquire("busy-%d" % n, provider="anthropic")
    h.fire("subagent_start", parent_session_id="main", parent_turn_id="t9", parent_subagent_id=None,
           child_session_id="child-auto", child_subagent_id=sid, child_role="leaf", child_goal=GOAL)

    assert h.tool("read_file", {"path": "a"}, "child-auto").action is None
    assert h.tool("web_search", {"query": "x"}, "child-auto").action == "block"
    assert "past the agent limiter's caps" in caplog.text
