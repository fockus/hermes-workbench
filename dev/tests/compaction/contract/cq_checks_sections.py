"""Checkers for the deterministic sections (REQ-008, REQ-010, REQ-012, REQ-016).

Product surface (``compaction.plugin.sections``), per design.md § Interfaces:
``build_file_index(messages) -> list[FileEntry]`` (path, ops, final_state, last_touch_turn);
``build_tool_journal(messages) -> (list[ToolCallEntry], dict[tool, older_count])`` with the
last 20 calls detailed (tool, args_brief ≤ 120, status ok|error, spill_path);
``render_user_messages(messages, session_id) -> str``. REQ-016 also reads the engine's
``QualityCompressor._latest_user_task_snapshot(messages)`` (the stock task-snapshot seam).
"""
import json
from pathlib import Path

import cq_checks_spill as spill_checks
import cq_contract as cq

DELEGATION = ("[ASYNC DELEGATION BATCH COMPLETE — d-77]\nA background fan-out unit you dispatched earlier — "
              "2 subagent(s) — has finished; its consolidated results are below.")
KEEP_GOING = "[keep-going] 3 todo items are still open: continue with the next one."
REAL_TASK = "REAL TASK: make the parser accept trailing commas"


def _turn(i: int, call: dict, result: str) -> list:
    return [{"role": "user", "content": "step %d" % i}, call, cq.tool_result(call["tool_calls"][0]["id"], result)]


FILE_OPS = [
    ("read_file", {"path": "src/a1.py"}), ("read_file", {"path": "src/a2.py"}),
    ("read_file", {"path": "src/a3.py"}), ("read_file", {"path": "src/a4.py"}),
    ("read_file", {"path": "src/a5.py"}), ("read_file", {"path": "src/b1.py"}),
    ("read_file", {"path": "src/b2.py"}),
    ("patch", {"path": "src/b1.py", "old_string": "x = 1", "new_string": "x = 2"}),
    ("write_file", {"path": "src/b2.py", "content": "print('b2')\n"}),
    ("write_file", {"path": "src/c1.py", "content": "print('c1')\n"}),
    ("terminal", {"command": "rm -f src/a5.py"}),
]
EXPECTED_FILES = {
    "src/a1.py": ({"read"}, "exists"), "src/a2.py": ({"read"}, "exists"),
    "src/a3.py": ({"read"}, "exists"), "src/a4.py": ({"read"}, "exists"),
    "src/a5.py": ({"read", "deleted"}, "deleted"), "src/b1.py": ({"read", "edited"}, "exists"),
    "src/b2.py": ({"read", "edited"}, "exists"), "src/c1.py": ({"created"}, "exists"),
}


def file_history() -> list:
    out = [{"role": "system", "content": "sys"}]
    for i, (tool, args) in enumerate(FILE_OPS):
        result = json.dumps({"output": "", "exit_code": 0}) if tool == "terminal" else "ok: %s" % args["path"]
        out += _turn(i, cq.tool_call("f%d" % i, tool, args), result)
    return out


def check_req_008(p, tmp) -> list:
    entries = {e.path: e for e in p.sections.build_file_index(file_history())}
    v = []
    if set(entries) != set(EXPECTED_FILES):
        v.append("file index paths %s, expected %s" % (sorted(entries), sorted(EXPECTED_FILES)))
    for path, (ops, state) in EXPECTED_FILES.items():
        e = entries.get(path)
        if e is None:
            continue
        if set(e.ops) != ops:
            v.append("%s ops %s, expected %s" % (path, sorted(e.ops), sorted(ops)))
        if e.final_state != state:
            v.append("%s final_state %r, expected %r" % (path, e.final_state, state))
    if {"src/a1.py", "src/b1.py", "src/c1.py", "src/a5.py"} <= set(entries):
        order = [entries[x].last_touch_turn for x in ("src/a1.py", "src/b1.py", "src/c1.py", "src/a5.py")]
        if not order[0] < order[1] < order[2] < order[3]:
            v.append("last_touch_turn does not follow the order of last touches: %s" % order)
    return v


def journal_history(spilled: str) -> list:
    out = [{"role": "system", "content": "sys"}]
    for i in range(35):
        args = {"path": "src/j%02d.py" % i}
        tool = "read_file"
        result = "ok %d" % i
        if i == 30:
            result = json.dumps({"error": "file not found: src/j30.py"})
        elif i == 32:
            tool, args = "write_file", {"path": "src/j32.py", "content": "y" * 5000}
        elif i == 33:
            tool, args, result = "terminal", {"command": "pytest -q"}, spilled
        out += _turn(i, cq.tool_call("j%d" % i, tool, args), result)
    return out


def check_req_010(p, tmp) -> list:
    with cq.hermes_home(tmp) as home:
        spilled = p.spill.transform_tool_result(**spill_checks.hook_kwargs(
            spill_checks.big_text(20000), "cq-j", "j33"))
        spill_path = cq.spill_path_in(spilled or "", home)
        if spill_path is None:
            return ["the spill hook wrote no file for the journal fixture"]
        detailed, counts = p.sections.build_tool_journal(journal_history(spilled))
    v = []
    if len(detailed) != 20:
        return ["journal keeps %d calls in detail, expected the last 20" % len(detailed)]
    for offset, entry in enumerate(detailed):
        i = 15 + offset
        want = {32: "write_file", 33: "terminal"}.get(i, "read_file")
        if entry.tool != want:
            v.append("detailed entry %d is %r, expected %r (call %d)" % (offset, entry.tool, want, i))
        if len(entry.args_brief) > 120:
            v.append("call %d args_brief is %d chars" % (i, len(entry.args_brief)))
        if want == "read_file" and "j%02d" % i not in entry.args_brief:
            v.append("call %d args_brief %r lacks its path" % (i, entry.args_brief))
        if entry.status != ("error" if i == 30 else "ok"):
            v.append("call %d status %r" % (i, entry.status))
        expect_spill = spill_path if i == 33 else None
        if (Path(entry.spill_path) if entry.spill_path else None) != expect_spill:
            v.append("call %d spill_path %r, expected %r" % (i, entry.spill_path, expect_spill and str(expect_spill)))
    if dict(counts) != {"read_file": 15}:
        v.append("older calls as counts %r, expected {'read_file': 15}" % (dict(counts),))
    return v


def _users(texts: list) -> list:
    out = [{"role": "system", "content": "sys"}]
    for i, t in enumerate(texts):
        out += [{"role": "user", "content": t}, {"role": "assistant", "content": "ack %d" % i}]
    return out


def _long(i: int, n: int) -> str:
    return ("U%d says: " % i + "".join("word%d-%d " % (i, k) for k in range(n)))[:n]


def check_req_012(p, tmp) -> list:
    v = []
    three = [_long(i, 12000) for i in range(3)]
    out = p.sections.render_user_messages(_users(three), "sess-abc")
    for i, t in enumerate(three):
        if t not in out:
            v.append("user message %d of three (12000 chars) is not kept whole" % i)
    six = [_long(i, 9000) for i in range(6)]
    out = p.sections.render_user_messages(_users(six), "sess-abc")
    for i in (2, 3, 4, 5):
        if six[i] not in out:
            v.append("newest message %d is not kept whole within 40000 chars" % i)
    for i in (0, 1):
        if six[i] in out:
            v.append("older message %d is kept whole past the 40000-char budget" % i)
        if six[i][:40] not in out:
            v.append("older message %d is not quoted" % i)
    if "session_search" not in out or "sess-abc" not in out:
        v.append("older messages carry no session_search pointer with the session id")
    return v


def synthetic_history() -> list:
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": REAL_TASK},
            {"role": "assistant", "content": "on it"}, {"role": "user", "content": KEEP_GOING},
            {"role": "assistant", "content": "continuing"}, {"role": "user", "content": DELEGATION}]


def check_req_016(p, tmp) -> list:
    v = []
    history = synthetic_history()
    out = p.sections.render_user_messages(history, "sess-abc")
    if REAL_TASK not in out:
        v.append("the real user message is missing from the user-message section")
    if "ASYNC DELEGATION" in out or "[keep-going]" in out:
        v.append("a synthetic row appears in the user-message section")
    snapshot = p.engine.QualityCompressor._latest_user_task_snapshot(history) or ""
    if "REAL TASK" not in snapshot or "ASYNC DELEGATION" in snapshot:
        v.append("the task snapshot is not the real user task: %r" % snapshot[:120])
    return v
