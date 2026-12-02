"""Evaluation and release gate (compaction-quality Task 7: REQ-017, REQ-018).

Fake sessions and fake models: the scoring math per category, exact grading against the session and
what followed it, never-drop accounting, the gate verdict, and the ``gate`` command end to end over a
real Hermes ``state.db`` built in a temp dir. The only fake is the model boundary ``call_llm``.
"""
import json
import re

import cq_contract as cq
import pytest
from cq_eval_world import applied_config, judged, local_route, model

from compaction.eval import probes, run

CATEGORIES = ("goal", "constraints", "accepted_decisions", "rejected_decisions", "changed_files",
              "open_tasks", "next_step", "exact_error_text")
SUMMARY = ("## Goal\nship the parser\n\n## Constraints & Preferences\nno new deps\n\n## Key Decisions\nuse v2\n\n"
           "## Current Work\nsrc/p.py\n\n## Next Step\nrun the tests")


def sessions(n):
    return [probes.Session([{"role": "user", "content": "task %d" % i}], "s%d" % i) for i in range(n)]


# --- Scoring (REQ-017) -------------------------------------------------------------------------------

def test_every_category_scores_the_share_of_sessions_answered_right():
    def grade(full, category, given):
        index = int(full.session_id[1:])
        return category == "goal" or (category == "changed_files" and index < 3)

    scores = run.score_sessions(sessions(10), lambda m: m, lambda m, c: "", grade)

    assert set(probes.CATEGORIES) == set(CATEGORIES)
    assert scores == {c: 0.0 for c in CATEGORIES} | {"goal": 1.0, "changed_files": 0.3}


def test_probes_are_answered_from_the_compaction_and_graded_against_the_full_session():
    seen = []

    def compact(messages):
        return [{"role": "user", "content": "SUMMARY of " + messages[0]["content"]}]

    run.score_sessions(sessions(10), compact, lambda m, c: seen.append(("answer", m[0]["content"])) or "",
                       lambda full, c, a: seen.append(("grade", full[0]["content"])) or True)

    assert {kind for kind, text in seen if text.startswith("SUMMARY")} == {"answer"}
    assert {kind for kind, text in seen if text.startswith("task")} == {"grade"}
    assert len(seen) == 2 * 10 * len(CATEGORIES)


@pytest.mark.parametrize("n", [9, 21])
def test_fewer_than_10_or_more_than_20_sessions_are_refused(n):
    with pytest.raises(ValueError):
        run.score_sessions(sessions(n), lambda m: m, lambda m, c: "", lambda f, c, a: True)


def test_each_task_runs_with_and_without_compaction_and_2_to_3_are_required():
    outcomes = run.compare_tasks(["fix", "port"], lambda task, compaction: "%s-%s" % (task, compaction))

    assert outcomes == {"fix": {"with": "fix-True", "without": "fix-False"},
                        "port": {"with": "port-True", "without": "port-False"}}
    for tasks in (["fix"], ["a", "b", "c", "d"]):
        with pytest.raises(ValueError):
            run.compare_tasks(tasks, lambda task, compaction: True)


# --- Exact grading of files, errors and the next step -----------------------------------------------

def history():
    fail = json.dumps({"output": "collected 3 items\nE   AssertionError: expected 3, got 4\n", "exit_code": 1})
    return [{"role": "user", "content": "fix it"},
            cq.tool_call("a", "write_file", {"path": "src/new.py", "content": "x"}), cq.tool_result("a", "{}"),
            cq.tool_call("b", "patch", {"path": "src/old.py", "old_string": "a", "new_string": "b"}),
            cq.tool_result("b", "{}"),
            cq.tool_call("c", "read_file", {"path": "README.md"}), cq.tool_result("c", "text"),
            cq.tool_call("d", "terminal", {"command": "pytest -q"}), cq.tool_result("d", fail),
            {"role": "assistant", "content": "looking"},
            cq.tool_call("e", "terminal", {"command": "pytest -q tests/test_p.py"}), cq.tool_result("e", "ok")]


def test_session_is_cut_before_an_assistant_tool_call_and_keeps_what_followed():
    session = probes.split_session(history(), "s1", share=0.9)

    assert session.session_id == "s1" and session.future[0]["tool_calls"][0]["id"] == "e"
    assert list(session) + session.future == history()


@pytest.mark.parametrize("category, right, wrong", [
    ("changed_files", "I created src/new.py and patched src/old.py", "I patched src/old.py"),
    ("exact_error_text", "it said: E   AssertionError: expected 3, got 4", "an assertion about 3 and 4 failed"),
    ("next_step", "next: terminal `pytest -q tests/test_p.py`", "run the tests again"),
])
def test_files_errors_and_next_step_are_graded_by_exact_match(category, right, wrong):
    session = probes.split_session(history(), "s1", share=0.9)

    assert probes.exact_match(session, category, right) is True
    assert probes.exact_match(session, category, wrong) is False


# --- Never-drop fields and the gate (REQ-018) ---------------------------------------------------------

def compaction_of(before, summary, carrier=True):
    text = carried(summary) if carrier else summary
    return [before[0], {"role": "user", "content": text}] + before[-2:]


def carried(summary, live=""):
    """``summary`` in stock's handoff carrier (prefix, body, end marker), live text after the marker."""
    from agent.context_compressor import _SUMMARY_END_MARKER, ContextCompressor

    return ContextCompressor._with_summary_prefix(summary) + "\n\n" + _SUMMARY_END_MARKER + live


FILES = ("\n\n## File Index\n- src/new.py — created; exists; last touch turn 1\n"
         "- src/old.py — edited; exists; last touch turn 2\n- README.md — read; exists; last touch turn 3")


def middle_user_history():
    """``history()`` with a user message in the part that is compacted away."""
    out = history()
    out.insert(3, {"role": "user", "content": "keep the old API"})
    return out


def test_never_drop_share_counts_the_required_sections_of_each_summary():
    before = history()
    full = SUMMARY + FILES + "\n\n## User Messages\n> fix it"

    assert probes.never_drop_kept([(before, compaction_of(before, full))]) == 1.0
    assert probes.never_drop_kept([(before, compaction_of(before, full.replace("## Next Step", "## Later")))]) < 1.0
    no_files = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "a"},
                {"role": "user", "content": "b"}, {"role": "assistant", "content": "c"}]
    assert probes.never_drop_kept([(no_files, compaction_of(no_files, SUMMARY + "\n\n## User Messages\n> hi"))]) == 1.0


UNKEPT = {
    "empty file index": SUMMARY + "\n\n## File Index\n\n## User Messages\n> keep the old API",
    "unrelated file index": SUMMARY + "\n\n## File Index\n- src/other.py — edited; exists; last touch turn 1"
    "\n\n## User Messages\n> keep the old API",
    "a changed path missing": SUMMARY + "\n\n## File Index\n- src/new.py — created; exists; last touch turn 1"
    "\n\n## User Messages\n> keep the old API",
    "a path only inside a longer path": SUMMARY + FILES.replace("- src/old.py", "- vendor/src/old.py")
    + "\n\n## User Messages\n> keep the old API",
    "a path only in prose": SUMMARY + FILES.replace("- src/old.py — edited; exists; last touch turn 2",
                                                    "src/old.py was edited too") + "\n\n## User Messages\n> keep the old API",
    "a reshaped user quote": SUMMARY + FILES + "\n\n## User Messages\n> keep the old",
    "empty user messages": SUMMARY + FILES + "\n\n## User Messages\n",
    "unrelated user messages": SUMMARY + FILES + "\n\n## User Messages\n> please deploy",
    "empty goal": SUMMARY.replace("ship the parser", "") + FILES + "\n\n## User Messages\n> keep the old API",
    "template next step": SUMMARY.replace("run the tests", "[The exact next action, so the agent can resume.]")
    + FILES + "\n\n## User Messages\n> keep the old API",
}


@pytest.mark.parametrize("summary", list(UNKEPT.values()), ids=list(UNKEPT))
def test_a_never_drop_section_counts_only_when_its_body_holds_the_facts(summary):
    before = middle_user_history()
    full = SUMMARY + FILES + "\n\n## User Messages\n> keep the old API"
    assert probes.never_drop_kept([(before, compaction_of(before, full))]) == 1.0

    assert probes.never_drop_kept([(before, compaction_of(before, summary))]) < 1.0


def test_a_long_user_message_counts_only_whole_or_in_its_exact_shortened_form():
    """Astra round 2 blocker: not a 60-character prefix. The verbatim block, the exact cut form or the exact
    older-message quote; anything else fails."""
    from compaction.plugin import sections

    long = "keep the old API for the v1 clients until the migration window closes " + "x" * 300 + " END-A"
    before = history()
    before.insert(3, {"role": "user", "content": long})
    kept = SUMMARY + FILES + "\n\n## User Messages\n%s\n[user message 1]\n%s" % (
        sections.VERBATIM_LINE, sections.quote_lines(long))
    quoted = SUMMARY + FILES + "\n\n## User Messages\n1 older message(s), quoted; full text via x:\n> %s\n%s" % (
        sections._quote(long), sections.VERBATIM_LINE)
    same_head = kept.replace("END-A", "END-B")

    assert probes.never_drop_kept([(before, compaction_of(before, kept))]) == 1.0
    assert probes.never_drop_kept([(before, compaction_of(before, quoted))]) == 1.0
    assert probes.never_drop_kept([(before, compaction_of(before, same_head))]) < 1.0


@pytest.mark.parametrize("where", ["after the end marker", "before the merge delimiter"])
def test_a_section_in_the_live_part_of_a_merged_row_does_not_count(where):
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER

    before = middle_user_history()
    without = SUMMARY.replace("\n\n## Next Step\nrun the tests", "") + FILES + "\n\n## User Messages\n> keep the old API"
    live = "\n\n## Next Step\nrun the tests"
    text = (carried(without, live) if where == "after the end marker"
            else live.strip() + "\n" + _MERGED_SUMMARY_DELIMITER + "\n" + carried(without))
    after = [before[0], {"role": "user", "content": text}] + before[-2:]

    assert probes.never_drop_kept([(before, after)]) < 1.0


def test_headings_outside_the_summary_carrier_do_not_count():
    before = middle_user_history()
    full = SUMMARY + FILES + "\n\n## User Messages\n> keep the old API"

    assert probes.never_drop_kept([(before, compaction_of(before, full, carrier=False))]) < 1.0


def test_a_user_message_the_summary_was_folded_into_is_not_counted_as_compacted_away():
    session = [{"role": "user", "content": "GOAL: port module 0; constraint: no new deps", "_db_persisted": True,
                "message_uid": "u1", "timestamp": 1795135593.2}]  # as SessionDB returns a row
    for i in range(20):
        session += [cq.tool_call("w%d" % i, "write_file", {"path": "src/m%d.py" % i, "content": "x"}),
                    cq.tool_result("w%d" % i, json.dumps({"bytes_written": 1}))]
    with cq.fake_llm(lambda n, kwargs: cq.llm_response(SUMMARY)):
        out = run._compactor(run._quality)(probes.split_session(session))

    assert "GOAL: port module 0" in cq.content_of(out) and "## User Messages" not in cq.content_of(out)
    assert probes.never_drop_kept([(probes.split_session(session), out)]) == 1.0


def test_gate_passes_an_engine_at_or_above_stock_with_every_field_kept():
    stock = {c: [True] * 6 + [False] * 4 for c in CATEGORIES}

    assert run.gate(stock, dict(stock), 1.0) == []
    assert run.gate(stock, {c: [True] * 7 + [False] * 3 for c in CATEGORIES}, 1.0) == []


def test_gate_refuses_a_regression_an_unscored_category_and_a_missing_never_drop_field():
    stock = {c: [True] * 6 + [False] * 4 for c in CATEGORIES}

    assert any("next_step" in r for r in run.gate(stock, dict(stock, next_step=[True] * 4 + [False] * 6), 1.0))
    assert any("goal" in r for r in run.gate(stock, {c: [True] * 10 for c in CATEGORIES if c != "goal"}, 1.0))
    assert run.gate(stock, {c: [True] * 10 for c in CATEGORIES}, 0.99)


# --- The gate command over a real state.db ----------------------------------------------------------

def test_long_sessions_load_from_state_db_cut_before_a_tool_call(state_db):
    loaded = run.load_sessions(state_db, 10)

    assert sorted(s.session_id for s in loaded) == ["sess-%02d" % s for s in range(10)]
    assert all(s.future and s.future[0].get("tool_calls") for s in loaded)


def test_gate_command_prints_both_engines_scores_and_passes_on_the_applied_config(state_db, capsys):
    with cq.fake_llm(model(SUMMARY)) as calls, judged(model(SUMMARY)) as asked:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=applied_config())

    out = capsys.readouterr().out
    assert code == 0 and "stock" in out and "quality" in out and all(c in out for c in CATEGORIES)
    assert {c.get("task") for c in calls} == {"compression"} and asked, "the judge only on its pinned client"


def test_gate_command_refuses_on_a_dropped_field_or_a_changed_config(state_db, capsys):
    with cq.fake_llm(model(SUMMARY.replace("## Goal", "## Aim"))), judged(model(SUMMARY)):  # Current Work / Next Step would be derived
        dropped = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=applied_config())
    changed = applied_config()
    changed["compression"]["threshold"] = 0.5
    with cq.fake_llm(model(SUMMARY)), judged(model(SUMMARY)):
        drifted = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=changed)

    out = capsys.readouterr().out
    assert dropped == drifted == 1 and "never-drop" in out and "compression.threshold" in out


def test_gate_command_runs_the_scripted_tasks_with_and_without_compaction(state_db, capsys, monkeypatch, tmp_path):
    from cq_fake_provider import FakeProvider, scripted_reader

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    readers = iter(scripted_reader, None)  # a fresh scripted main model for every task run
    with FakeProvider(lambda messages: policy(messages)) as provider, cq.fake_llm(model(SUMMARY)), judged(model(SUMMARY)):
        policy = None
        local_route(monkeypatch, provider)

        def route():
            nonlocal policy
            policy = next(readers)
            return provider.agent_kwargs()

        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "2"],
                        config=applied_config(), task_route=route)

    out = capsys.readouterr().out
    assert code == 0
    for name in ("collect-codes", "keep-the-constraint"):
        assert re.search(r"task %s: with compaction (passed|failed) \(\d+ compactions\); without passed" % name, out)
