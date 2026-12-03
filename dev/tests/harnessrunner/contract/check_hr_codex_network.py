"""Contract checker hr_codex_network — REQ-014: network on in the Codex sandbox unless a step sets it to false."""

import hr_checks_run as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report


def test_hr_codex_network_on_unless_the_step_turns_it_off(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    violations = []
    try:
        runner = probe.make_runner("REQ-014")
        for network in (None, True, False):
            before = len(sb.calls("codex"))
            runner.run_step(probe.make_spec(sb, "REQ-014", task_id="t-net-%s" % network, harness="codex",
                                            network=network))
            violations += checks.check_network(sb.calls("codex")[before]["argv"], network is not False)
    finally:
        reap(sb)
    report(violations)
