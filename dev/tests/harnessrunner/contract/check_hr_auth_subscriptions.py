"""Contract checker hr_auth_subscriptions — REQ-007 allowlisted child env without API keys,
REQ-008 login checked before the start and recorded, REQ-009 API-key login refused with fallback."""

import hr_checks_policy as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report


def test_hr_auth_subscriptions_env_scrubbed_and_login_checked(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    violations = []
    try:
        runner = probe.make_runner("REQ-007")
        for harness, fake, login in (("claude-code", "claude", ["auth", "status"]),
                                     ("codex", "codex", ["login", "status"])):
            result = runner.run_step(probe.make_spec(sb, "REQ-007", task_id="t-auth-" + fake, harness=harness))
            calls = sb.calls(fake)
            violations += checks.check_child_env(calls[0]["env"]) if calls else []
            violations += checks.check_login_checked(sb.log(fake), login, probe.as_dict(result),
                                                     probe.ledger_lines(sb))
    finally:
        reap(sb)
    report(violations)


def test_hr_auth_subscriptions_api_key_login_is_not_started_and_falls_back(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("claude", auth="apiKey")
    sb.profile("claude-code", 'fallback_chain:\n  - "codex:gpt-5.6-sol"\n')
    try:
        result = probe.make_runner("REQ-009").run_step(probe.make_spec(sb, "REQ-009", task_id="t-apikey"))
    finally:
        reap(sb)
    report(checks.check_refused_with_fallback(len(sb.calls("claude")), len(sb.calls("codex")),
                                              probe.as_dict(result)))
