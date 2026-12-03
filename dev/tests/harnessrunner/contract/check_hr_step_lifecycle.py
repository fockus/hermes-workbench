"""Contract checker hr_step_lifecycle — REQ-002 headless JSON runs and fix-round resume,
REQ-029 resume by session id after a Hermes restart, REQ-030 stop ends the tree within 10 s."""

import json
import os
import signal
import subprocess
import sys
import time

import hr_checks_run as checks
import hr_contract_probe as probe
from hr_contract_support import Background, Sandbox, pid_alive, reap, report

FAKE = {"claude-code": "claude", "codex": "codex"}


def test_hr_step_lifecycle_headless_run_and_fix_round_resume(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    violations = []
    try:
        runner = probe.make_runner("REQ-002")
        for harness, fake in FAKE.items():
            first = runner.run_step(probe.make_spec(sb, "REQ-002", task_id="t-fix-" + fake, harness=harness))
            second = runner.run_step(probe.make_spec(sb, "REQ-002", task_id="t-fix-" + fake, harness=harness,
                                                     prompt="Fix round", session_id=first.session_id))
            calls = sb.calls(fake)
            violations += checks.check_headless_json(harness, calls[0]["argv"])
            violations += checks.check_fix_round(harness, first.session_id, calls[-1]["argv"], second.session_id)
    finally:
        reap(sb)
    report(violations)


def test_hr_step_lifecycle_restart_resumes_from_session_id(tmp_path, monkeypatch):
    """Hermes is a separate process that is SIGKILLed mid-step; a fresh Runner resumes the step."""
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("codex", runs=[{"hang": 30}, {}])
    api = probe.api("REQ-029")
    spec = {"task_id": "t-restart", "harness": "codex"}
    script = tmp_path / "hermes_child.py"
    script.write_text(
        "import json, sys\nsys.path[:0] = json.loads(sys.argv[1])\n"
        "import hr_contract_probe as probe\nfrom hr_contract_support import Sandbox\n"
        "class SB: pass\nsb = SB()\nsb.root, sb.cwd, sb.mb_path = map(__import__('pathlib').Path, sys.argv[2:5])\n"
        "probe.make_runner('REQ-029').run_step(probe.make_spec(sb, 'REQ-029', **json.loads(sys.argv[5])))\n")
    child = subprocess.Popen([sys.executable, "-I", str(script), json.dumps(sys.path), str(sb.root), str(sb.cwd),
                              str(sb.mb_path), json.dumps(spec)], start_new_session=True)
    try:
        started = probe.wait_for(lambda: sb.calls("codex"), 20)
        if not started:
            report(checks.check_restart_resume("codex", "<never started>", None, None))
        session = started[0]["session"]
        time.sleep(1)
        os.killpg(child.pid, signal.SIGKILL)
        child.wait(10)
        os.kill(started[0]["pid"], signal.SIGKILL)
        result = api.Runner().resume("t-restart")
        calls = sb.calls("codex")
        argv = calls[1]["argv"] if len(calls) > 1 else None
        report(checks.check_restart_resume("codex", session, argv, getattr(result, "session_id", None)))
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
        reap(sb)


def test_hr_step_lifecycle_stop_ends_the_process_tree_within_10s(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"hang": 120, "spawn_child": True, "ignore_sigterm": True}])
    try:
        runner = probe.make_runner("REQ-030")
        bg = Background(runner.run_step, probe.make_spec(sb, "REQ-030", task_id="t-stop", hard_timeout=300))
        children = probe.wait_for(lambda: [r["child_pid"] for r in sb.log("claude") if "child_pid" in r], 20)
        pids = [c["pid"] for c in sb.calls("claude")] + list(children or [])
        started = time.time()
        runner.stop("t-stop")
        bg.join(15)
        probe.wait_for(lambda: not any(pid_alive(p) for p in pids), 12 - (time.time() - started))
        elapsed = time.time() - started
        report(checks.check_stop(elapsed, [p for p in pids if pid_alive(p)]))
    finally:
        reap(sb)
