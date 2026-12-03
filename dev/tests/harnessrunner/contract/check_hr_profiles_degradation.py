"""Contract checker hr_profiles_degradation — REQ-025 profiles layered plugin default, user
($HERMES_HOME/harness/<h>.yaml), project (<cwd>/.hermes/harness/<h>.yaml); REQ-026 a harness whose
CLI lost the flags it relies on is disabled with a warning while the others keep working."""

import warnings

import hr_checks_policy as checks
import hr_checks_run as run_checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report, violation


def test_hr_profiles_degradation_layers_apply_in_order(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.profile("claude-code", "models:\n  opus: claude-user-id\n")
    violations = []
    try:
        runner = probe.make_runner("REQ-025")
        runner.run_step(probe.make_spec(sb, "REQ-025", task_id="t-user", model="opus", effort="high"))
        sb.profile("claude-code", "models:\n  opus: claude-project-id\n", project=True)
        runner.run_step(probe.make_spec(sb, "REQ-025", task_id="t-project", model="opus", effort="high"))
    finally:
        reap(sb)
    user, project = sb.calls("claude")[0]["argv"], sb.calls("claude")[1]["argv"]
    violations += checks.check_layered_model(user, "claude-user-id")
    violations += checks.check_layered_model(project, "claude-project-id")
    if run_checks.opt(project, "--effort") != "high":
        violations.append(violation("REQ-025", "the plugin default effort table was lost under the overrides"))
    report(violations)


def test_hr_profiles_degradation_changed_cli_is_disabled_others_keep_working(tmp_path, monkeypatch, caplog,
                                                                             capsys):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.configure("codex", help={"codex": "Usage: codex\n", "codex_exec": "Usage: codex exec\n",
                                "codex_exec_resume": "Usage: codex exec resume\n"})
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            probe.register("REQ-026")
            runner = probe.make_runner("REQ-026")
            codex = runner.run_step(probe.make_spec(sb, "REQ-026", task_id="t-codex-gone", harness="codex"))
            claude = runner.run_step(probe.make_spec(sb, "REQ-026", task_id="t-claude-ok"))
        text = probe.diagnostics(caplog, capsys, caught, codex.reply)
    finally:
        reap(sb)
    report(checks.check_degraded(len(sb.calls("codex")), codex.exit_status, text, claude.exit_status))
