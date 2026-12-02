"""Deterministic summary sections (compaction-quality Task 3: REQ-008, REQ-010, REQ-012, REQ-016).

Fixture histories in the Hermes message shape; the spilled result is produced by the real spill
hook under a private ``HERMES_HOME``. No model is involved.
"""
import json

import pytest

DELEGATION = ("[ASYNC DELEGATION BATCH COMPLETE — d-77]\nA background fan-out unit you dispatched earlier — "
              "2 subagent(s) — has finished; its consolidated results are below.")
KEEP_GOING = "[keep-going] 3 todo items are still open: continue with the next one."


def call(cid, tool, args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}]}


def result(cid, content):
    return {"role": "tool", "tool_call_id": cid, "content": content}


def turns(ops, results=None):
    """One user row, one call and its result per op; ``results`` overrides by op index."""
    out = [{"role": "system", "content": "sys"}]
    for i, (tool, args) in enumerate(ops):
        out += [{"role": "user", "content": "step %d" % i}, call("c%d" % i, tool, args),
                result("c%d" % i, (results or {}).get(i, "ok"))]
    return out


def sections():
    from compaction.plugin import sections as module

    return module


# --- File index (REQ-008) -------------------------------------------------------------------

EIGHT_FILES = [
    ("read_file", {"path": "src/a1.py"}), ("read_file", {"path": "src/a2.py"}),
    ("read_file", {"path": "src/a3.py"}), ("read_file", {"path": "src/a4.py"}),
    ("read_file", {"path": "src/a5.py"}), ("read_file", {"path": "src/b1.py"}),
    ("read_file", {"path": "src/b2.py"}),
    ("patch", {"path": "src/b1.py", "old_string": "x = 1", "new_string": "x = 2"}),
    ("write_file", {"path": "src/b2.py", "content": "print('b2')\n"}),
    ("write_file", {"path": "src/c1.py", "content": "print('c1')\n"}),
    ("terminal", {"command": "rm -f src/a5.py"}),
]


def index_of(messages):
    return {e.path: e for e in sections().build_file_index(messages)}


def test_file_index_lists_eight_files_with_ops_and_final_state():
    entries = index_of(turns(EIGHT_FILES, {10: json.dumps({"output": "", "exit_code": 0})}))

    assert {p: (set(e.ops), e.final_state) for p, e in entries.items()} == {
        "src/a1.py": ({"read"}, "exists"), "src/a2.py": ({"read"}, "exists"),
        "src/a3.py": ({"read"}, "exists"), "src/a4.py": ({"read"}, "exists"),
        "src/a5.py": ({"read", "deleted"}, "deleted"), "src/b1.py": ({"read", "edited"}, "exists"),
        "src/b2.py": ({"read", "edited"}, "exists"), "src/c1.py": ({"created"}, "exists"),
    }
    order = [entries[p].last_touch_turn for p in ("src/a1.py", "src/b1.py", "src/c1.py", "src/a5.py")]
    assert order == sorted(order) and len(set(order)) == 4


def test_file_index_reads_v4a_patches_and_terminal_moves():
    patch = "*** Begin Patch\n*** Add File: new.py\n+x\n*** Update File: old.py\n@@\n-a\n+b\n" \
            "*** Delete File: gone.py\n*** End Patch"
    entries = index_of(turns([
        ("patch", {"mode": "patch", "patch": patch}),
        ("terminal", {"command": "mv tmp/a.txt tmp/b.txt && cp b.cfg c.cfg; touch log.txt 2>/dev/null"}),
    ]))

    assert {p: (set(e.ops), e.final_state) for p, e in entries.items()} == {
        "new.py": ({"created"}, "exists"), "old.py": ({"edited"}, "exists"), "gone.py": ({"deleted"}, "deleted"),
        "tmp/a.txt": ({"deleted"}, "deleted"), "tmp/b.txt": ({"created"}, "exists"),
        "c.cfg": ({"created"}, "exists"), "log.txt": ({"created"}, "exists"),
    }


def test_file_index_ignores_failed_calls():
    entries = index_of(turns(
        [("read_file", {"path": "missing.py"}), ("terminal", {"command": "rm keep.py"})],
        {0: json.dumps({"error": "file not found: missing.py"}), 1: json.dumps({"output": "denied", "exit_code": 1})},
    ))

    assert entries == {}


def test_file_index_renders_as_a_section():
    module = sections()
    text = module.render_file_index(module.build_file_index(turns(EIGHT_FILES)))

    assert text.startswith("## File Index\n")
    assert "src/a5.py" in text and "deleted" in text and "src/c1.py" in text and "created" in text


# --- Tool journal (REQ-010) -----------------------------------------------------------------

@pytest.fixture
def spilled(tmp_path, monkeypatch):
    """A 20000-char terminal result passed through the real spill hook: (context text, file path)."""
    from compaction.plugin import spill

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    text = spill.transform_tool_result(tool_name="terminal", result="pytest output line\n" * 1100,
                                       session_id="s1", tool_call_id="c33")
    return text, str(next((tmp_path / "hermes").rglob("c33-*.txt")))  # one file per result, named by the call


def journal_history(spilled_text):
    ops, results = [], {}
    for i in range(35):
        ops.append(("read_file", {"path": "src/j%02d.py" % i}))
    ops[32] = ("write_file", {"path": "src/j32.py", "content": "y" * 5000})
    ops[33] = ("terminal", {"command": "pytest -q"})
    results[30] = json.dumps({"error": "file not found: src/j30.py"})
    results[33] = spilled_text
    return turns(ops, results)


def test_journal_keeps_last_20_calls_in_detail_and_older_as_counts(spilled):
    spilled_text, spill_path = spilled

    detailed, counts = sections().build_tool_journal(journal_history(spilled_text))

    assert [e.tool for e in detailed] == ["read_file"] * 17 + ["write_file", "terminal", "read_file"]
    assert "src/j15.py" in detailed[0].args_brief and "src/j34.py" in detailed[-1].args_brief
    assert [e.status for e in detailed].count("error") == 1 and detailed[15].status == "error"
    assert detailed[18].spill_path == spill_path
    assert [e.spill_path for e in detailed if e.spill_path] == [spill_path]
    assert dict(counts) == {"read_file": 15}


def test_journal_args_brief_is_bounded_to_120_chars(spilled):
    detailed, _ = sections().build_tool_journal(journal_history(spilled[0]))

    assert max(len(e.args_brief) for e in detailed) <= 120
    assert detailed[17].args_brief.startswith("path=src/j32.py")


def test_journal_marks_an_unanswered_call_as_error():
    history = [{"role": "user", "content": "go"}, call("x", "terminal", {"command": "sleep 999"})]

    detailed, counts = sections().build_tool_journal(history)

    assert [(e.tool, e.status) for e in detailed] == [("terminal", "error")] and counts == {}


def test_journal_renders_counts_and_spill_paths(spilled):
    module = sections()
    detailed, counts = module.build_tool_journal(journal_history(spilled[0]))

    text = module.render_tool_journal(detailed, counts)

    assert text.startswith("## Tool Journal\n")
    assert "read_file" in text and "15" in text and spilled[1] in text and "error" in text


# --- User messages (REQ-012) and synthetic rows (REQ-016) ------------------------------------

def users(texts):
    out = [{"role": "system", "content": "sys"}]
    for i, t in enumerate(texts):
        out += [{"role": "user", "content": t}, {"role": "assistant", "content": "ack %d" % i}]
    return out


def long_message(i, n):
    return ("U%d says:\n" % i + "".join("word%d-%d " % (i, k) for k in range(n)))[:n]


def quoted(text):
    """A verbatim message as the section holds it: every line quoted, like stock's lean user section."""
    return "\n".join("> " + line if line else ">" for line in text.split("\n"))


def test_three_long_user_messages_are_kept_whole():
    three = [long_message(i, 12000) for i in range(3)]

    out = sections().render_user_messages(users(three), "sess-abc")

    assert out.startswith("## User Messages\n")
    assert all(quoted(t) in out for t in three)
    assert out.index(quoted(three[0])) < out.index(quoted(three[1])) < out.index(quoted(three[2]))


def test_older_messages_past_40000_chars_become_quotes_with_a_session_search_pointer():
    six = [long_message(i, 9000) for i in range(6)]

    out = sections().render_user_messages(users(six), "sess-abc")

    assert all(quoted(six[i]) in out for i in (2, 3, 4, 5))
    assert not any(quoted(six[i]) in out for i in (0, 1))
    assert six[0][:40].replace("\n", " ") in out, "the oldest is a quote"
    assert quoted(six[1][:2000]) in out and "message cut to its first" in out, "the rest of the budget goes to the next"
    assert "session_search(" in out and "sess-abc" in out


def test_quotes_are_bounded_for_very_long_sessions():
    many = [long_message(i, 2000) for i in range(300)]

    out = sections().render_user_messages(users(many), "sess-abc")

    assert len(out) < 60000
    assert quoted(many[-1]) in out


SYNTHETIC_ROWS = [
    DELEGATION, KEEP_GOING, "[System: Your previous response was truncated by the output length limit.]",
    "[IMPORTANT: Background process proc_1 finished with exit code 0]", "   ",
]


@pytest.mark.parametrize("row", SYNTHETIC_ROWS)
def test_synthetic_rows_are_not_user_messages(row):
    module = sections()
    history = users(["REAL TASK: make the parser accept trailing commas", row])

    out = module.render_user_messages(history, "sess-abc")

    assert module.is_synthetic({"role": "user", "content": row})
    assert "REAL TASK" in out and (not row.strip() or row not in out)


def test_flagged_todo_snapshot_row_is_synthetic():
    row = {"role": "user", "content": "1. finish the parser", "_todo_snapshot_synthetic": True}

    assert sections().is_synthetic(row)
    assert not sections().is_synthetic({"role": "user", "content": "1. finish the parser"})


def test_no_real_user_rows_render_nothing():
    assert sections().render_user_messages(users([DELEGATION]), "sess-abc") == ""


def test_task_snapshot_skips_delegation_and_keep_going_notices():
    from compaction.plugin.engine import QualityCompressor

    history = users(["REAL TASK: make the parser accept trailing commas", KEEP_GOING, DELEGATION])

    snapshot = QualityCompressor._latest_user_task_snapshot(history)

    assert "REAL TASK" in snapshot and "ASYNC DELEGATION" not in snapshot and "keep-going" not in snapshot


# --- Spilled results are judged by their spill file (orchestrator fix, wave-1 dispatch 3) ------

def spilled_terminal(tmp_path, monkeypatch, cid, exit_code):
    """A real-shaped terminal result (``output`` first, ``exit_code`` last) passed through the spill hook."""
    from compaction.plugin import spill

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    raw = json.dumps({"output": "make: building target\n" * 400, "exit_code": exit_code, "error": None})
    return spill.transform_tool_result(tool_name="terminal", result=raw, session_id="s1", tool_call_id=cid)


def test_spilled_terminal_failure_is_an_error_in_the_journal(tmp_path, monkeypatch):
    preview = spilled_terminal(tmp_path, monkeypatch, "t1", 2)
    history = turns([("terminal", {"command": "make"})], {0: preview})

    detailed, _ = sections().build_tool_journal(history)

    assert '"exit_code"' not in preview
    assert [(e.status, bool(e.spill_path)) for e in detailed] == [("error", True)]


def test_spilled_success_stays_ok_in_the_journal(tmp_path, monkeypatch):
    history = turns([("terminal", {"command": "make"})], {0: spilled_terminal(tmp_path, monkeypatch, "t1", 0)})

    assert [e.status for e in sections().build_tool_journal(history)[0]] == ["ok"]


def test_spilled_failed_delete_is_not_counted_in_the_file_index(tmp_path, monkeypatch):
    preview = spilled_terminal(tmp_path, monkeypatch, "t1", 1)

    assert "src/gone.py" not in index_of(turns([("terminal", {"command": "rm src/gone.py && make"})], {0: preview}))


def test_a_spill_path_outside_the_spill_folder_does_not_decide_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    forged = tmp_path / "forged.txt"
    forged.write_text(json.dumps({"output": "x", "exit_code": 1}))

    assert sections().failed('{"output": "fine"\n... [preview]\nFull output: %s' % forged) is False
