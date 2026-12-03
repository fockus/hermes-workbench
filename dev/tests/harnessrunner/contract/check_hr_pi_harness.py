"""Contract checker hr_pi_harness (phase 2) — Pi as the third harness: REQ-002 headless rpc run and
session resume, REQ-003 live steer through rpc, REQ-004 model and thinking, REQ-006 schema in the
prompt with validation, REQ-010 paid API only for allowlisted providers, recorded as api."""

import time

import hr_checks_phase2 as checks
import hr_checks_run as run_checks
import hr_contract_probe as probe
from hr_contract_support import Background, Sandbox, reap, report

PROFILE = ("models:\n  deep: deepseek/deepseek-contract\n  moon: moonshot/kimi-contract\n"
           "efforts:\n  high: high\npaid_api_allowlist:\n  - deepseek\n")
SCHEMA = {"type": "object", "properties": {"pi_verdict": {"type": "string"}}, "required": ["pi_verdict"]}


def test_hr_pi_harness_rpc_run_steer_schema_and_paid_api(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.link_skill("pi", sb.skills)
    sb.profile("pi", PROFILE)
    sb.configure("pi", runs=[{}, {}, {"hang": 8}, {"structured": {"other": 1}}],
                 auth_check={"deepseek": {"status": "ready"}, "moonshot": {"status": "ready"}})
    violations = []
    try:
        runner = probe.make_runner("REQ-002")
        spec = {"harness": "pi", "model": "deep", "effort": "high"}
        first = runner.run_step(probe.make_spec(sb, "REQ-002", task_id="t-pi", **spec))
        second = runner.run_step(probe.make_spec(sb, "REQ-002", task_id="t-pi", session_id=first.session_id,
                                                 prompt="Fix round", **spec))
        calls = sb.calls("pi")
        violations += checks.check_pi_start(calls[0]["argv"], "deepseek/deepseek-contract", "high")
        violations += run_checks.check_fix_round("pi", first.session_id, calls[1]["argv"], second.session_id)
        bg = Background(runner.run_step, probe.make_spec(sb, "REQ-003", task_id="t-pi-steer", **spec))
        probe.wait_for(lambda: len(sb.calls("pi")) >= 3, 20)
        time.sleep(0.5)
        sent_at = time.time()
        runner.send("t-pi-steer", "pi-steer-1", "steer")
        bg.join(40)
        violations += run_checks.check_live_steer(sent_at, [r for r in sb.log("pi") if "stdin" in r], "pi-steer-1")
        before = len([r for r in sb.log("pi") if "stdin" in r])
        bad = runner.run_step(probe.make_spec(sb, "REQ-006", task_id="t-pi-schema", output_schema=SCHEMA, **spec))
        stdin = [r for r in sb.log("pi") if "stdin" in r][before:]
        violations += checks.check_pi_schema_prompt(stdin, "pi_verdict", probe.as_dict(bad))
        before = len(sb.calls("pi"))
        refused = runner.run_step(probe.make_spec(sb, "REQ-010", task_id="t-pi-moon", harness="pi", model="moon"))
        violations += checks.check_paid_api(probe.as_dict(first), probe.as_dict(refused),
                                            len(sb.calls("pi")) - before)
    finally:
        reap(sb)
    report(violations)
