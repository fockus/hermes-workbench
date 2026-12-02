"""The verbatim tail keeps the last complete turn whole (REQ-013): stock's lean-tail demotion of tool
results older than its newest rounds must not stub a result of that turn.

Real wiring: the engine from ``compaction.plugin.register`` over the installed Hermes ``ContextCompressor``
(lean tail mode, the stock demotion pass); the only fake is the summary model ``call_llm``.
"""
import cq_contract as cq
from cq_int_world import TEMPLATE_SUMMARY, Session, agent_engine, private_home

from compaction.plugin import register


def _last_turn_with_many_rounds(s, rounds=10):
    s.user("LAST-TURN: inspect every module")
    ids = [s.tool("read_file", {"path": "src/mod%02d.py" % i}, "module %02d line\n" % i * 120) for i in range(rounds)]
    s.assistant("LAST-TURN-DONE")
    return ids


def test_last_complete_turn_tool_results_stay_verbatim_past_stock_demotion_rounds(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    ctx = cq.FakeContext()
    register(ctx)
    s = Session(ctx)
    s.user("GOAL: port the module")
    for i in range(40):
        s.tool("read_file", {"path": "src/old%d.py" % i}, "old %d\n" % i * 900)
        s.user("user says %d" % i)
        s.assistant("ok %d" % i)
    ids = _last_turn_with_many_rounds(s)
    originals = {m["tool_call_id"]: m["content"] for m in s.messages if m.get("tool_call_id") in ids}
    eng = agent_engine(ctx)

    with cq.fake_llm(lambda n, kwargs: cq.llm_response(TEMPLATE_SUMMARY)):
        out = eng.compress(s.messages, force=True)

    assert len(out) < len(s.messages), "a compaction happened"
    kept = {m["tool_call_id"]: m["content"] for m in out if m.get("tool_call_id") in ids}
    assert kept == originals, "every tool result of the last complete turn is kept verbatim"
    assert out[-1]["content"] == "LAST-TURN-DONE"


def test_last_turn_restoration_stops_at_the_tail_budget_newest_first():
    from compaction.plugin import tail

    before = [{"role": "user", "content": "go"}] + [{"role": "tool", "tool_call_id": "t%d" % i, "content": "x" * 4000}
                                                    for i in range(3)]
    after = before[:1] + [{"role": "tool", "tool_call_id": "t%d" % i, "content": "[stub]"} for i in range(3)]

    out = tail.keep_last_turn(before, after, 0, 0, budget_tokens=1500)

    assert [m["content"] for m in out[1:]] == ["[stub]", "[stub]", "x" * 4000], "only what fits, newest first"


def _long_history(s):
    s.user("GOAL: port the module")
    for i in range(40):
        s.tool("read_file", {"path": "src/old%d.py" % i}, "old %d\n" % i * 900)
        s.user("user says %d" % i)
        s.assistant("ok %d" % i)


def _compacted(monkeypatch, tmp_path, build):
    private_home(monkeypatch, tmp_path)
    ctx = cq.FakeContext()
    register(ctx)
    s = Session(ctx)
    _long_history(s)
    ids = build(s)
    originals = {m["tool_call_id"]: m["content"] for m in s.messages if m.get("tool_call_id") in ids}
    with cq.fake_llm(lambda n, kwargs: cq.llm_response(TEMPLATE_SUMMARY)):
        out = agent_engine(ctx).compress(s.messages, force=True)
    assert len(out) < len(s.messages), "a compaction happened"
    return originals, {m["tool_call_id"]: m["content"] for m in out if m.get("tool_call_id") in ids}


def test_a_duplicate_read_of_the_last_turn_is_restored_from_before_stock_pruned_it(monkeypatch, tmp_path):
    """Astra round 2: restoration reads the turn as it was before stock's prune, not its prune stubs."""
    def build(s):
        s.user("LAST-TURN: compare the module before and after")
        ids = [s.tool("read_file", {"path": "src/same.py"}, "same line\n" * 300) for _ in range(2)]
        s.assistant("LAST-TURN-DONE")
        return ids

    originals, kept = _compacted(monkeypatch, tmp_path, build)
    assert kept == originals


def test_a_new_request_with_no_work_yet_leaves_the_last_completed_turn_protected(monkeypatch, tmp_path):
    def build(s):
        ids = _last_turn_with_many_rounds(s)
        s.user("NEW: now do the next module")
        return ids

    originals, kept = _compacted(monkeypatch, tmp_path, build)
    assert kept == originals


def test_restoration_charges_the_whole_retained_tail_against_the_budget():
    from compaction.plugin import tail

    before = [{"role": "user", "content": "y" * 4000}, {"role": "tool", "tool_call_id": "t", "content": "x" * 4000}]
    after = before[:1] + [{"role": "tool", "tool_call_id": "t", "content": "[stub]"}]

    out = tail.keep_last_turn(before, after, 0, 0, budget_tokens=1500)

    assert out[1]["content"] == "[stub]", "1000 retained tokens leave no room for a 1000-token body"


def test_a_turn_still_in_tool_work_leaves_the_previous_completed_turn_protected(monkeypatch, tmp_path):
    """judge-C G5: compaction after a tool response, before the final answer: the protected turn is the last
    completed one (its duplicate read unstubbed), and the turn in progress is kept too, when both fit."""
    def build(s):
        s.user("DONE-TURN: compare the module before and after")
        ids = [s.tool("read_file", {"path": "src/same.py"}, "same line\n" * 300) for _ in range(2)]
        s.assistant("DONE-TURN-ANSWER")
        s.user("NOW: check the other module")
        return ids + [s.tool("read_file", {"path": "src/other.py"}, "other line\n" * 300)]

    originals, kept = _compacted(monkeypatch, tmp_path, build)
    assert kept == originals
