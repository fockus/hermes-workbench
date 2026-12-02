"""Contract checker hr_live_control — REQ-003 live steer for Claude Code and queue-then-resume for
Codex, REQ-019 idle timeout: stop, one resume, then failure."""

import time

import hr_checks_run as checks
import hr_contract_probe as probe
from hr_contract_support import Background, Sandbox, reap, report


def test_hr_live_control_claude_steer_reaches_stdin_within_5s(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"hang": 8}])
    try:
        runner = probe.make_runner("REQ-003")
        bg = Background(runner.run_step, probe.make_spec(sb, "REQ-003", task_id="t-steer"))
        probe.wait_for(lambda: [r for r in sb.log("claude") if "stdin" in r] or sb.calls("claude"), 20)
        time.sleep(0.5)
        sent_at = time.time()
        runner.send("t-steer", "contract-steer-1", "steer")
        bg.join(40)
        stdin = [r for r in sb.log("claude") if "stdin" in r]
        report(checks.check_live_steer(sent_at, stdin, "contract-steer-1"))
    finally:
        reap(sb)


def test_hr_live_control_codex_message_is_queued_and_delivered_through_resume(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("codex", runs=[{"hang": 3}, {}])
    try:
        runner = probe.make_runner("REQ-003")
        bg = Background(runner.run_step, probe.make_spec(sb, "REQ-003", task_id="t-queue", harness="codex"))
        started = probe.wait_for(lambda: sb.calls("codex"), 20)
        runner.send("t-queue", "contract-queued-1", "steer")
        bg.join(40)
        session = started[0]["session"] if started else "<never started>"
        report(checks.check_codex_queue(sb.calls("codex"), session, "contract-queued-1"))
    finally:
        reap(sb)


def test_hr_live_control_silent_step_is_stopped_resumed_once_then_failed(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"silent": True, "silent_seconds": 120}])
    try:
        runner = probe.make_runner("REQ-019")
        bg = Background(runner.run_step, probe.make_spec(sb, "REQ-019", task_id="t-idle", idle_timeout=1,
                                                         hard_timeout=120))
        result = bg.join(60)
        calls = sb.calls("claude")
        session = calls[0]["session"] if calls else "<never started>"
        report(checks.check_idle(calls, session, getattr(result, "exit_status", None)))
    finally:
        reap(sb)
