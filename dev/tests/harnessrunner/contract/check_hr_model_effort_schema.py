"""Contract checker hr_model_effort_schema — REQ-004 model and effort through the profile tables,
REQ-005 nearest higher effort with a warning, REQ-006 native schema flags, jsonschema, no retry."""

import warnings

import hr_checks_run as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, reap, report

CLAUDE = "models:\n  opus: claude-opus-contract\nefforts:\n  high: high\n"
CODEX = ("models:\n  gpt-5.6-sol: gpt-sol-contract\nefforts:\n  low: e-low\n  medium: e-medium\n"
         "  high: e-high\n  xhigh: null\n  max: e-max\n")
SCHEMA = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"]}


def sandbox(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.profile("claude-code", CLAUDE)
    sb.profile("codex", CODEX)
    return sb


def test_hr_model_effort_schema_model_and_effort_from_profile_tables(tmp_path, monkeypatch):
    sb = sandbox(tmp_path, monkeypatch)
    try:
        runner = probe.make_runner("REQ-004")
        runner.run_step(probe.make_spec(sb, "REQ-004", task_id="t-me-c", model="opus", effort="high"))
        runner.run_step(probe.make_spec(sb, "REQ-004", task_id="t-me-x", harness="codex", model="gpt-5.6-sol",
                                        effort="high"))
    finally:
        reap(sb)
    report(checks.check_model_effort("claude-code", sb.calls("claude")[0]["argv"], "claude-opus-contract", "high")
           + checks.check_model_effort("codex", sb.calls("codex")[0]["argv"], "gpt-sol-contract", "e-high"))


def test_hr_model_effort_schema_missing_level_becomes_nearest_higher(tmp_path, monkeypatch, caplog, capsys):
    sb = sandbox(tmp_path, monkeypatch)
    caplog.set_level("WARNING")
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = probe.make_runner("REQ-005").run_step(probe.make_spec(
                sb, "REQ-005", task_id="t-xhigh", harness="codex", model="gpt-5.6-sol", effort="xhigh"))
    finally:
        reap(sb)
    argv_effort = checks.config_values(sb.calls("codex")[0]["argv"]).get("model_reasoning_effort")
    report(checks.check_effort_fallback(argv_effort, "e-max", result.effort,
                                        probe.diagnostics(caplog, capsys, caught, result.reply)))


def test_hr_model_effort_schema_native_schema_validated_without_retry(tmp_path, monkeypatch):
    sb = sandbox(tmp_path, monkeypatch)
    sb.configure("claude", runs=[{"structured": {"verdict": "pass"}}, {"structured": {"other": 1}}])
    sb.configure("codex", runs=[{"structured": {"verdict": "pass"}}])
    violations = []
    try:
        runner = probe.make_runner("REQ-006")
        for task, harness, fake, valid in (("t-s-ok", "claude-code", "claude", True),
                                           ("t-s-bad", "claude-code", "claude", False),
                                           ("t-s-codex", "codex", "codex", True)):
            before = len(sb.calls(fake))
            result = runner.run_step(probe.make_spec(sb, "REQ-006", task_id=task, harness=harness,
                                                     output_schema=SCHEMA))
            calls = sb.calls(fake)[before:]
            violations += checks.check_schema_passed(harness, calls[0], SCHEMA)
            violations += checks.check_schema_result(probe.as_dict(result), valid, len(calls))
    finally:
        reap(sb)
    report(violations)
