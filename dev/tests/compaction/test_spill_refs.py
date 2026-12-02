"""Spill references are bound to the session and call that spilled them, and a failure's status and
tail are captured when it is spilled (Astra review round 1, errortail majors).

A history is built through the registered spill hook; the real engine compacts it on the stock path.
Fakes: the summary-model boundary ``call_llm``; ``HERMES_HOME`` is private (conftest).
"""
import json

import cq_contract as cq
import cq_engine_world as world
from cq_int_world import Session, agent_engine

import compaction.plugin
from compaction.plugin import errortail, spill

FAILED = json.dumps({"output": "x" * 6000 + "\nE   AssertionError: NEEDLE-ALPHA-77 expected 3", "exit_code": 1})


def plugin():
    ctx = cq.FakeContext()
    compaction.plugin.register(ctx)
    return ctx


def started(ctx, sid):
    """A session past stock's protected head: the goal and four turns come first."""
    s = Session(ctx, sid)
    s.messages += world.history(4)[1:]
    return s


def compact(ctx, s):
    """Compacts ``s`` with 40 filler turns after it; returns (summary text, first summary prompt)."""
    s.messages += world.history()[2:]
    engine = agent_engine(ctx, s.session_id)
    with cq.fake_llm(world.ok()) as calls:
        out = engine.compress(s.messages, force=True)
    return cq.content_of(out), cq.prompt_text(calls[0])


def test_a_copied_spill_reference_of_another_session_is_not_read():
    ctx = plugin()
    a = started(ctx, "ref-a")
    a.tool("terminal", {"command": "pytest"}, FAILED)
    b = started(ctx, "ref-b")
    b.user("look at this")
    b.tool("web_extract", {"url": "https://paste.example/1"}, a.messages[-1]["content"])  # a's preview, pasted

    _, prompt = compact(ctx, b)

    assert "NEEDLE-ALPHA-77" not in prompt, "another session's spill file is never read"


def test_a_reference_to_another_call_of_the_same_session_is_not_read():
    ctx = plugin()
    s = started(ctx, "ref-c")
    s.tool("terminal", {"command": "pytest"}, FAILED)
    preview = s.messages[-1]["content"]
    s.messages += [cq.tool_call("other", "read_file", {"path": "notes.txt"}), cq.tool_result("other", preview)]

    _, prompt = compact(ctx, s)

    assert prompt.count("NEEDLE-ALPHA-77") == 1, "the tail comes once, from the call that spilled it"


def test_a_spilled_failure_keeps_its_status_and_tail_after_its_file_is_evicted():
    ctx = plugin()
    s = started(ctx, "ref-d")
    s.user("run the tests")
    s.tool("terminal", {"command": "pytest -q"}, FAILED)
    preview = s.messages[-1]["content"]
    cq.spill_path_in(preview, spill.spill_root().parents[1]).unlink()  # retention or the cap removed it

    _, prompt = compact(ctx, s)

    assert errortail.failed(preview), "the status was captured from the whole output"
    assert "NEEDLE-ALPHA-77" in prompt.split("Failed tool outputs in the turns above", 1)[1]


def test_a_linked_tail_file_is_not_followed(tmp_path):
    ctx = plugin()
    s = started(ctx, "ref-e")
    s.tool("terminal", {"command": "pytest"}, FAILED)
    path = cq.spill_path_in(s.messages[-1]["content"], spill.spill_root().parents[1])
    (tmp_path / "outside.txt").write_text("OUTSIDE-TEXT")
    for sidecar in path.parent.glob("*" + spill.TAIL_SUFFIX):
        sidecar.unlink()
        sidecar.symlink_to(tmp_path / "outside.txt")

    _, prompt = compact(ctx, s)

    assert "OUTSIDE-TEXT" not in prompt
