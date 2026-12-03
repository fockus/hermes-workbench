"""The code-mode eval marker (codemode/eval/exempt.py sets ``orchestrator_exempt = True`` on the eval's agent, AGR-095):
an active parent carrying exactly that marker counts as unattended, so orchestrator mode neither refuses its codemode
nor its writes; no marker, or a truthy value that is not ``True``, leaves enforcement as it was."""

from types import SimpleNamespace

import pytest
from sa_fakes import FakeContext

WRITE = {"path": "README.md", "content": "x"}


def _load(settings=None):
    import subagents

    ctx = FakeContext(settings)
    subagents.register(ctx)
    return ctx


def _write(ctx, session):
    results = [cb(tool_name="write_file", args=WRITE, session_id=session, task_id=session, turn_id="t1",
                  tool_call_id="c1") for cb in ctx.hooks.get("pre_tool_call", [])]
    results = [r for r in results if r is not None]
    return results[0] if results else None


def _parent(**marker):
    return SimpleNamespace(session_id="main", _current_turn_id="t1", provider="anthropic", **marker)


@pytest.fixture
def check(hermes):
    from subagents import _unattended

    return _unattended(SimpleNamespace())


def test_exempt_parent_counts_as_unattended(check):
    from agent.subagent_lifecycle import bind_subagent_parent

    with bind_subagent_parent(_parent(orchestrator_exempt=True)):
        assert check() is True


@pytest.mark.parametrize("marker", [{}, {"orchestrator_exempt": False}, {"orchestrator_exempt": 1},
                                    {"orchestrator_exempt": "true"}])
def test_parent_without_the_exact_marker_stays_attended(check, marker):
    from agent.subagent_lifecycle import bind_subagent_parent

    with bind_subagent_parent(_parent(**marker)):
        assert check() is False


def test_no_active_parent_stays_attended(check):
    assert check() is False


def test_exempt_parent_may_write_where_a_plain_parent_is_blocked(hermes):
    from agent.subagent_lifecycle import bind_subagent_parent

    ctx = _load()
    for cb in ctx.hooks["pre_llm_call"]:
        cb(session_id="main", user_message="fix the typo")

    with bind_subagent_parent(_parent()):
        blocked = _write(ctx, "main")
    with bind_subagent_parent(_parent(orchestrator_exempt=True)):
        allowed = _write(ctx, "main")

    assert blocked["action"] == "block" and allowed is None
