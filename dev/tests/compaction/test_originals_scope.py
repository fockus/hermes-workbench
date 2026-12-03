"""Kept tool bodies belong to one session lineage: a reset, a session end or a rebind to another session
forgets them; a compaction's session rotation keeps them (Astra review round 1, originals major).
The engine comes from the registered plugin; lifecycle calls are the ones Hermes makes."""
from types import SimpleNamespace

import cq_contract as cq
import cq_engine_world as world
import pytest

import compaction.plugin
from compaction.plugin import originals

FAILED_A = '{"output": "session A failure", "exit_code": 1}'


def engine_of_a():
    engine, violations = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    assert not violations
    engine.bind_session_state(None, "sess-a")
    originals.remember(engine, [cq.tool_result("call_1", FAILED_A)])
    return engine


def body_restored(engine):
    stub = [cq.tool_call("call_1", "terminal", {"command": "make"}), cq.tool_result("call_1", "[pruned]")]
    return originals.restore(engine, stub)[-1]["content"]


LEAVES = {
    "rebind to another session": lambda e: e.bind_session_state(None, "sess-b"),
    "reset": lambda e: e.on_session_reset(),
    "session end": lambda e: e.on_session_end("sess-a", []),
    "start of an unrelated session": lambda e: e.on_session_start("sess-c", boundary_reason="resume"),
}


@pytest.mark.parametrize("leave", list(LEAVES.values()), ids=list(LEAVES))
def test_leaving_the_session_forgets_its_kept_bodies(leave):
    engine = engine_of_a()

    leave(engine)

    assert body_restored(engine) == "[pruned]"


def test_a_compaction_rotation_keeps_the_lineages_bodies():
    engine = engine_of_a()

    engine.on_session_start("sess-a2", boundary_reason="compression", old_session_id="sess-a")

    assert body_restored(engine) == FAILED_A
