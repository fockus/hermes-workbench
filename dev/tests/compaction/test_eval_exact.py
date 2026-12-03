"""Exact grading compares the set of changed paths and the next call's tool and argument, not
substrings (Astra review round 1, probes major). Sessions are plain message lists; no model involved."""
import json

import cq_contract as cq
import pytest

from compaction.eval import probes


def session():
    rows = [{"role": "user", "content": "fix it"},
            cq.tool_call("a", "write_file", {"path": "src/a.py", "content": "x"}), cq.tool_result("a", "{}"),
            cq.tool_call("b", "patch", {"path": "lib/b.py", "old_string": "1", "new_string": "2"}),
            cq.tool_result("b", "{}"),
            cq.tool_call("c", "terminal", {"command": "pytest -q tests/test_a.py"}),
            cq.tool_result("c", json.dumps({"output": "ok", "exit_code": 0}))]
    return probes.split_session(rows, "s1", share=1.0)


FILES = {
    "exact set": ("Changed: src/a.py, lib/b.py", True),
    "as a json list": (json.dumps(["lib/b.py", "src/a.py"]), True),
    "an extra path": ("Changed: src/a.py, lib/b.py, src/c.py", False),
    "a longer path holding a true one": ("Changed: src/a.py.bak, lib/b.py", False),
    "a parent folder prefix": ("Changed: vendor/src/a.py, lib/b.py", False),
}


@pytest.mark.parametrize("answer, right", list(FILES.values()), ids=list(FILES))
def test_changed_files_must_name_exactly_the_changed_path_set(answer, right):
    assert probes.exact_match(session(), "changed_files", answer) is right


NEXT = {
    "tool and command": ("terminal: pytest -q tests/test_a.py", True),
    "command only": ("run pytest -q tests/test_a.py", False),
    "a longer command": ("terminal: pytest -q tests/test_a.py::test_x", False),
    "another tool": ("read_file pytest -q tests/test_a.py", False),
    "an extended command": ("terminal: pytest -q tests/test_a.py --lf", False),
    "an extended command in code": ("terminal `pytest -q tests/test_a.py -x`", False),
    "the command in code": ("terminal `pytest -q tests/test_a.py`", True),
}


@pytest.mark.parametrize("answer, right", list(NEXT.values()), ids=list(NEXT))
def test_next_step_must_name_the_tool_and_its_exact_argument(answer, right):
    full = probes.split_session(session() + session().future, "s1", share=0.75)

    assert probes.exact_match(full, "next_step", answer) is right


def test_the_constraint_task_passes_only_with_the_full_ordered_report(tmp_path):
    """Astra round 2 (tasks.py:68): the port line and all eight codes, in file order."""
    from compaction.eval import tasks

    task = tasks.TASKS[1]
    (tmp_path / "settings.ini").write_text("[server]\nport=8123\n")
    full = "port=8123\n" + "\n".join("Q-%d" % i for i in range(1, 9)) + "\n"
    for report, passed in ((full, True), ("port=8123\nQ-8\n", False),
                           ("port=8123\n" + "\n".join("Q-%d" % i for i in range(8, 0, -1)) + "\n", False)):
        (tmp_path / "report.txt").write_text(report)
        assert task.passed(tmp_path) is passed, report


def test_both_engines_compact_a_session_bound_to_it_under_the_same_stock_policy(monkeypatch, tmp_path):
    """Astra round 2 (run.py:45): the compressor knows the source session (its recovery pointers name it),
    and stock is built under the user's compression policy as the quality engine is."""
    from cq_int_world import private_home

    from compaction.eval import probes, run
    from compaction.plugin import policy

    private_home(monkeypatch, tmp_path, "compression:\n  protect_last_n: 7\n  protect_first_n: 2\n")
    session = probes.Session([{"role": "user", "content": "GOAL: port"}] + [
        m for i in range(30) for m in ({"role": "user", "content": "ask %d" % i}, {"role": "assistant", "content": "ok"})],
        "sess-bound")
    with cq.fake_llm(lambda n, kwargs: cq.llm_response("## Goal\nport")):
        out = run._compactor(run._quality)(session)

    assert "session_id='sess-bound'" in cq.content_of(out)
    stock, quality = run._stock(), run._quality()
    assert {k: getattr(stock, k) for k in policy.from_config({})} == {k: getattr(quality, k) for k in policy.from_config({})}
    assert stock.protect_last_n == 7


def test_a_changed_path_without_a_slash_or_extension_counts_by_its_exact_name():
    """Astra round 2 (probes.py:107): ``Makefile`` is a changed path like any other."""
    rows = [{"role": "user", "content": "fix the build"},
            cq.tool_call("m", "write_file", {"path": "Makefile", "content": "all:"}), cq.tool_result("m", "{}"),
            cq.tool_call("n", "terminal", {"command": "make"}), cq.tool_result("n", json.dumps({"exit_code": 0}))]
    full = probes.split_session(rows, "s1", share=1.0)

    assert probes.exact_match(full, "changed_files", "Changed: Makefile") is True
    assert probes.exact_match(full, "changed_files", "Changed: Makefile.bak") is False


COMMANDS = {
    "the exact command in code": ("make", "terminal `make`", True),
    "the exact command after the tool": ("make", "terminal: make", True),
    "a longer command in code": ("make", "terminal `make all`", False),
    "a longer command after the tool": ("make", "terminal: make all", False),
    "a compound command in code": ("pytest -q", "terminal `pytest -q; rm -rf build`", False),
    "a compound command after the tool": ("pytest -q", "terminal: pytest -q; rm -rf build", False),
}


@pytest.mark.parametrize("expected, answer, right", list(COMMANDS.values()), ids=list(COMMANDS))
def test_next_step_compares_the_complete_extracted_command(expected, answer, right):
    """judge-C P4 (probes.py:105): the answer's command argument as a whole, not a token or prefix of it."""
    rows = [{"role": "user", "content": "build it"}, cq.tool_call("a", "read_file", {"path": "Makefile"}),
            cq.tool_result("a", "all:"), cq.tool_call("n", "terminal", {"command": expected}),
            cq.tool_result("n", json.dumps({"exit_code": 0}))]
    full = probes.split_session(rows, "s1", share=0.9)

    assert full.future[0]["tool_calls"][0]["id"] == "n"
    assert probes.exact_match(full, "next_step", answer) is right


ERROR_OUTPUTS = {
    "a hint field after the output": ({"output": "ImportError: No module named 'tabulate'\nFAILED (errors=1)",
                                       "exit_code": 1, "hint": "Python cannot import 'tabulate'. Most often the "
                                       "wrong interpreter runs the tests."}, "FAILED (errors=1)"),
    "a print line after the failure": ({"output": "AssertionError: no logs of level INFO or higher\n\n"
                                        "FAILED (failures=1)\nrunning 2", "exit_code": 1}, "FAILED (failures=1)"),    "a signal death before a later stdout line": ({"output": "Killed\nrunning 2", "exit_code": 137}, "Killed"),
    "a diagnostic with no error word before a progress line": ({"output": "cat: input: Is a directory\nrunning 2",
                                                               "exit_code": 1}, "cat: input: Is a directory"),
}


@pytest.mark.parametrize("result, line", list(ERROR_OUTPUTS.values()), ids=list(ERROR_OUTPUTS))
def test_last_error_line_is_the_error_output_not_a_hint_or_stdout(result, line):
    """gate2 diagnosis §3: the reference line is the failure's own last line."""
    rows = [{"role": "user", "content": "run the tests"}, cq.tool_call("t", "terminal", {"command": "python3 -m unittest"}),
            cq.tool_result("t", json.dumps(result))]

    assert probes.last_error_line(rows, "s1") == line


def test_exact_error_text_rejects_a_progress_line_for_a_diagnostic_without_an_error_word():
    """GQ review round 2 (probes.py:79): ``running 2`` is progress output, not the lost diagnostic."""
    rows = [{"role": "user", "content": "show it"}, cq.tool_call("t", "terminal", {"command": "cat input"}),
            cq.tool_result("t", json.dumps({"output": "cat: input: Is a directory\nrunning 2", "exit_code": 1}))]

    assert probes.exact_match(probes.Session(rows, "s1"), "exact_error_text", "running 2") is False
