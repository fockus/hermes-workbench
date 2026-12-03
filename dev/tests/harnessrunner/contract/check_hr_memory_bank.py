"""Contract checker hr_memory_bank — REQ-022 one absolute MB_PATH for every harness, REQ-023 the
rendered agent prompt appended (not replacing), REQ-024 preflight blocks a harness without the
configured Memory Bank and prints the install command."""

import warnings

import hr_checks_policy as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report

MARKER = "RENDERED-AGENT mb-reviewer"


def test_hr_memory_bank_one_mb_path_and_appended_agent_prompt(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    try:
        runner = probe.make_runner("REQ-022")
        for harness in ("claude-code", "codex"):
            runner.run_step(probe.make_spec(sb, "REQ-022", task_id="t-mb-" + harness, harness=harness,
                                            agent_type="mb-reviewer"))
    finally:
        reap(sb)
    claude, codex = sb.calls("claude")[0], sb.calls("codex")[0]
    report(checks.check_mb_path([claude["env"], codex["env"]], str(sb.mb_path))
           + checks.check_agent_prompt("claude-code", claude, MARKER)
           + checks.check_agent_prompt("codex", codex, MARKER))


def test_hr_memory_bank_missing_or_foreign_skill_is_blocked(tmp_path, monkeypatch, caplog, capsys):
    sb = Sandbox(tmp_path, monkeypatch)
    other = tmp_path / "other-skill"
    other.mkdir()
    violations = []
    try:
        runner = probe.make_runner("REQ-024")
        for task, setup in (("t-no-mb", lambda: sb.unlink_skill("codex")),
                            ("t-other-mb", lambda: sb.link_skill("codex", other))):
            setup()
            before = len(sb.calls("codex"))
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                result = runner.run_step(probe.make_spec(sb, "REQ-024", task_id=task, harness="codex",
                                                         agent_type="mb-reviewer"))
            text = probe.diagnostics(caplog, capsys, caught, result.reply)
            violations += checks.check_mb_blocked(len(sb.calls("codex")) - before, result.exit_status, text)
    finally:
        reap(sb)
    report(violations)
