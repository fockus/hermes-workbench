"""Contract checker hr_tools — REQ-020: harness_list, harness_read, harness_send, harness_stop and
harness_resume are registered and act on the steps of this Hermes process."""

import time

import hr_checks_run as checks
import hr_contract_probe as probe
from hr_contract_support import Background, Sandbox, reap, report, violation


def test_hr_tools_list_read_send_stop_resume(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"lines": 3000, "reply": "TAIL-MARKER-END"}, {"hang": 60}])
    sb.configure("codex", runs=[{"error": "unknown"}, {}])
    ctx = probe.register("REQ-020")
    violations = checks.check_tools(ctx.tools)
    report(violations)
    try:
        runner = probe.make_runner("REQ-020")
        runner.run_step(probe.make_spec(sb, "REQ-020", task_id="t-long"))
        runner.run_step(probe.make_spec(sb, "REQ-020", task_id="t-fail", harness="codex"))
        bg = Background(runner.run_step, probe.make_spec(sb, "REQ-020", task_id="t-run", hard_timeout=300))
        probe.wait_for(lambda: len(sb.calls("claude")) >= 2, 20)
        violations += checks.check_list_output(probe.call_tool(ctx, "harness_list", {}),
                                               {"t-run": "running", "t-fail": "failed"})
        stream_bytes = 3000 * 260
        violations += checks.check_read_bounded(probe.call_tool(ctx, "harness_read", {"task_id": "t-long"}),
                                                stream_bytes, "TAIL-MARKER-END")
        sent_at = time.time()
        probe.call_tool(ctx, "harness_send", {"task_id": "t-run", "text": "tool-steer-1", "mode": "steer"})
        probe.wait_for(lambda: [r for r in sb.log("claude") if "tool-steer-1" in r.get("stdin", "")], 6)
        violations += [v.replace("REQ-003", "REQ-020") for v in checks.check_live_steer(
            sent_at, [r for r in sb.log("claude") if "stdin" in r], "tool-steer-1")]
        probe.call_tool(ctx, "harness_stop", {"task_id": "t-run"})
        bg.join(15)
        if bg.thread.is_alive():
            violations.append(violation("REQ-020", "harness_stop did not end the running step"))
        before = len(sb.calls("codex"))
        probe.call_tool(ctx, "harness_resume", {"task_id": "t-fail"})
        calls = sb.calls("codex")
        if len(calls) <= before or not checks.resumed_with("codex", calls[-1]["argv"], calls[0]["session"]):
            violations.append(violation("REQ-020", "harness_resume did not resume the failed Codex step"))
    finally:
        reap(sb)
    report(violations)
