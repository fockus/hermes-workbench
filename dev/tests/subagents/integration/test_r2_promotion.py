"""Astra review round 2, part 2 (track A, launch.py:264, launch.py:102, launch.py:99, __init__.py:109): stock runs
delegate_task only inside the agent loop (model_tools.py _AGENT_LOOP_TOOLS), so no stock path re-runs a queued
spawn through the host's full authorization. A queued spawn is therefore never relaunched by the plugin: when a
slot frees, its requester is told (in its own chat) to spawn it again, and the slot goes on to the next launch."""

import json

from sa_stock import delegate

GOAL = "Review the parser module and report every defect you find in detail"


def _queued(h, monkeypatch, main, notices, task=None):
    import hermes_cli.plugins_injection as injection
    from subagents.limiter import get_limiter

    monkeypatch.setattr(injection, "inject_plugin_message",
                        lambda ctx, content, role, **kw: notices.append((content, kw.get("session_key"))) or True)
    for n in range(4):
        get_limiter().acquire("busy-%d" % n, provider="anthropic")
    out = delegate(h, monkeypatch, main, {"tasks": [task or {"goal": GOAL, "name": "later"}]})
    assert json.loads(out.result)["status"] == "queued"
    return out


def _free(h):
    from subagents.launch import LEDGER

    LEDGER.held["child-other"] = "busy-0"
    h.fire("subagent_stop", parent_session_id="other", child_session_id="child-other", child_status="completed")


def test_a_promoted_spawn_is_never_relaunched_outside_the_agent_loop(boot, monkeypatch, main):
    import tools.delegate_tool as dt
    from subagents.limiter import RUNNING, get_limiter

    h, notices, relaunched = boot(), [], []
    _queued(h, monkeypatch, main, notices)
    monkeypatch.setattr(dt, "delegate_task", lambda **kw: relaunched.append(kw) or "{}")

    _free(h)

    assert relaunched == []
    assert len(notices) == 1 and "later" in notices[0][0] and "spawn it again" in notices[0][0]
    assert get_limiter().acquire("probe", provider="anthropic") == RUNNING  # the freed slot was handed back


def test_the_notice_goes_to_the_requesters_own_chat_key(boot, monkeypatch, main):
    from gateway.session_context import clear_session_vars, set_session_vars

    h, notices = boot(), []
    tokens = set_session_vars(session_key="agent:main:telegram:dm:42")
    try:
        _queued(h, monkeypatch, main, notices)
    finally:
        clear_session_vars(tokens)

    _free(h)

    assert notices and notices[0][1] == "agent:main:telegram:dm:42"
