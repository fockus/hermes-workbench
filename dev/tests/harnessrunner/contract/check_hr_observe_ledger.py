"""Contract checker hr_observe_ledger — REQ-028: the JSONL stream becomes kanban heartbeats,
comments and console lines with secrets masked, plus one cost-ledger line per step."""

import stat

import hr_checks_policy as checks
import hr_contract_probe as probe
from hr_contract_support import SECRET_SAMPLE, Sandbox, reap, report


def test_hr_observe_ledger_progress_and_one_ledger_line_per_step(tmp_path, monkeypatch, caplog, capsys):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"lines": 3, "secret": True}])
    sb.configure("codex", runs=[{"secret": True}])
    caplog.set_level("INFO")
    kanban, conn, claude_task, claude_beat = probe.kanban_task(sb, "claude step")
    _, _, codex_task, codex_beat = probe.kanban_task(sb, "codex step")
    try:
        runner = probe.make_runner("REQ-028")
        runner.run_step(probe.make_spec(sb, "REQ-028", task_id=claude_task))
        runner.run_step(probe.make_spec(sb, "REQ-028", task_id=codex_task, harness="codex"))
    finally:
        reap(sb)
    console = probe.diagnostics(caplog, capsys, [])
    ledger = probe.ledger_lines(sb)
    path = sb.hermes_home / "harness" / "ledger.jsonl"
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    violations = []
    for task, beat in ((claude_task, claude_beat), (codex_task, codex_beat)):
        after = conn.execute("SELECT claim_expires FROM tasks WHERE id = ?", (task,)).fetchone()[0]
        comments = [c.body for c in kanban.list_comments(conn, task)]
        violations += checks.check_observe(task, comments, (beat, after), console, ledger, 2, SECRET_SAMPLE, mode)
    report(sorted(set(violations), key=violations.index))
