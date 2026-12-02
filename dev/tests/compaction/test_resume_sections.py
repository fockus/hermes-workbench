"""A summary that replaces history always carries Current Work and Next Step (Astra review round 1,
engine major). The frozen REQ-005 check accepts a flash summary without them, so they are derived from
the compacted turns instead of rejecting the summary. Real stock path; fake: ``call_llm``."""
from types import SimpleNamespace

import cq_contract as cq
import cq_engine_world as world
import pytest

import compaction.plugin
from compaction.plugin.resume import CURRENT_WORK_NEXT_STEP

WRITTEN = ("## Goal\nfix the parser\n\n## Current Work\nediting src/parser.py tokenize()\n\n"
           "## Next Step\nrun pytest -q tests/test_parser.py")


def compacted(answer):
    agent, violations = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    assert not violations
    history = world.history()
    history[80:80] = [{"role": "user", "content": "now switch the lexer to v2"},
                      cq.tool_call("p1", "patch", {"path": "src/lexer.py", "old_string": "a", "new_string": "b"}),
                      cq.tool_result("p1", '{"success": true}'), {"role": "assistant", "content": "patched the lexer"}]
    with cq.fake_llm(lambda n, kwargs: cq.llm_response(answer)):
        return cq.content_of(agent.compress(history, force=True))


@pytest.mark.parametrize("answer", ["## Goal\nfix the parser",
                                    "## Goal\nfix the parser\n\n## Current Work\n[What was being worked on]\n\n"
                                    "## Next Step\n",
                                    "## Goal\nfix the parser" + CURRENT_WORK_NEXT_STEP], ids=["left-out", "unfilled", "the emitted template"])
def test_missing_current_work_and_next_step_are_derived_from_the_compacted_turns(answer):
    text = compacted(answer)

    work, step = world.section(text, "## Current Work"), world.section(text, "## Next Step")
    assert "read_file" in work and "src/f" in work, "the last compacted call"
    assert "now switch the lexer to v2" in step or "user says" in step, "the latest compacted user request"
    assert text.count("## Current Work") == 1 and text.count("## Next Step") == 1


def test_written_sections_are_kept_as_the_model_wrote_them():
    text = compacted(WRITTEN)

    assert "editing src/parser.py tokenize()" in world.section(text, "## Current Work")
    assert "derived" not in world.section(text, "## Next Step")
