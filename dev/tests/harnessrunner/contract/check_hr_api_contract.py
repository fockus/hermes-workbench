"""Contract checker hr_api_contract — REQ-001: one HarnessRunner API and one StepSpec/StepResult contract."""

import hr_checks_run as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report


def test_hr_api_contract_one_step_contract_for_every_harness(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    api = probe.api("REQ-001")
    report(checks.check_step_contract(api))
    try:
        runner = api.Runner()
        results = [runner.run_step(probe.make_spec(sb, "REQ-001", task_id="t-api-" + h, harness=h))
                   for h in ("claude-code", "codex")]
    finally:
        reap(sb)
    report(checks.check_result_shape(results, api.StepResult))
