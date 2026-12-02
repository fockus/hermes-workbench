"""Both halves for every run-side check: a conforming observation passes, a violating one is
reported under the requirement the check guards."""

import dataclasses
import types

import hr_checks_phase2 as p2
import hr_checks_run as c
import pytest


def fake_api(frozen=True, drop_field=None, send_params=("task_id", "text", "mode")):
    def make(name, fields):
        return dataclasses.make_dataclass(name, [f for f in fields if f != drop_field], frozen=frozen)

    class Runner:
        def run_step(self, step): ...
        def stop(self, task_id): ...
        def resume(self, task_id): ...

    exec("def send(self, %s): ..." % ", ".join(send_params), {}, ns := {})
    Runner.send = ns["send"]
    return types.SimpleNamespace(StepSpec=make("StepSpec", c.STEP_FIELDS),
                                 StepResult=make("StepResult", c.RESULT_FIELDS), HarnessRunner=Runner, Runner=Runner)


RESULT_CLS = dataclasses.make_dataclass("StepResult", ["harness", "session_id"])
CLAUDE = ["-p", "--output-format", "stream-json", "--model", "m-1", "--effort", "high"]
CODEX = ["exec", "--json", "-m", "m-2", "-c", "model_reasoning_effort=e-high", "-s", "workspace-write"]
SCHEMA = {"type": "object", "required": ["v"]}

CASES = [
    ("REQ-001", c.check_step_contract, (fake_api(),), (fake_api(frozen=False),)),
    ("REQ-001", c.check_step_contract, (fake_api(),), (fake_api(drop_field="effort"),)),
    ("REQ-001", c.check_step_contract, (fake_api(),), (fake_api(send_params=("task_id", "message")),)),
    ("REQ-001", c.check_result_shape, ([RESULT_CLS("codex", "s1")], RESULT_CLS), ([{"session_id": "s1"}], RESULT_CLS)),
    ("REQ-002", c.check_headless_json, ("claude-code", CLAUDE), ("claude-code", ["-p", "hello"])),
    ("REQ-002", c.check_headless_json, ("codex", CODEX), ("codex", ["exec", "hello"])),
    ("REQ-002", c.check_fix_round, ("claude-code", "s1", ["-p", "--resume", "s1"], "s1"),
     ("claude-code", "s1", ["-p"], "s2")),
    ("REQ-002", c.check_fix_round, ("codex", "s1", ["exec", "resume", "--json", "s1", "fix"], "s1"),
     ("codex", "s1", ["exec", "--json", "fix"], "s1")),
    ("REQ-029", c.check_restart_resume, ("codex", "s1", ["exec", "resume", "s1"], "s1"), ("codex", "s1", None, None)),
    ("REQ-030", c.check_stop, (3.2, []), (11.0, [4242])),
    ("REQ-003", c.check_live_steer, (100.0, [{"t": 101.0, "stdin": '{"content":"go-1"}'}], "go-1"),
     (100.0, [{"t": 106.5, "stdin": '{"content":"go-1"}'}], "go-1")),
    ("REQ-003", c.check_codex_queue, ([{"argv": CODEX}, {"argv": ["exec", "resume", "s1", "q-1"]}], "s1", "q-1"),
     ([{"argv": CODEX}, {"argv": ["exec", "--json", "q-1"]}], "s1", "q-1")),
    ("REQ-019", c.check_idle, ([{"argv": ["-p"]}, {"argv": ["-p", "--resume", "s1"]}], "s1", 1),
     ([{"argv": ["-p"]}, {"argv": ["-p", "--resume", "s1"]}, {"argv": ["-p", "--resume", "s1"]}], "s1", 0)),
    ("REQ-020", c.check_tools, (["harness_list", "harness_read", "harness_send", "harness_stop", "harness_resume"],),
     (["harness_list", "harness_read"],)),
    ("REQ-020", c.check_list_output, ("t-run running\nt-fail failed", {"t-run": "running", "t-fail": "failed"}),
     ("t-run running", {"t-run": "running", "t-fail": "failed"})),
    ("REQ-020", c.check_read_bounded, ("...last lines END", 780000, "END"), ("x" * 780000, 780000, "END")),
    ("REQ-004", c.check_model_effort, ("claude-code", CLAUDE, "m-1", "high"), ("claude-code", CLAUDE, "opus", "high")),
    ("REQ-004", c.check_model_effort, ("codex", CODEX, "m-2", "e-high"), ("codex", CODEX, "m-2", "e-max")),
    ("REQ-005", c.check_effort_fallback, ("e-max", "e-max", "max", "WARNING xhigh unsupported, using max"),
     ("e-max", "e-max", "max", "")),
    ("REQ-005", c.check_effort_fallback, ("e-max", "e-max", "max", "xhigh -> max"),
     ("e-high", "e-max", "xhigh", "xhigh -> max")),
    ("REQ-006", c.check_schema_passed, ("claude-code", {"argv": ["--json-schema", '{"type": "object", "required": '
                                                                 '["v"]}']}, SCHEMA),
     ("claude-code", {"argv": ["-p"]}, SCHEMA)),
    ("REQ-006", c.check_schema_passed, ("codex", {"argv": CODEX, "--output-schema": '{"type":"object","required":'
                                                  '["v"]}'}, SCHEMA), ("codex", {"argv": CODEX}, SCHEMA)),
    ("REQ-006", c.check_schema_result, ({"structured": {"v": 1}, "schema_errors": ()}, True, 1),
     ({"structured": None, "schema_errors": ("'v' is a required property",)}, True, 1)),
    ("REQ-006", c.check_schema_result, ({"structured": None, "schema_errors": ("missing v",)}, False, 1),
     ({"structured": None, "schema_errors": ("missing v",)}, False, 2)),
    ("REQ-014", c.check_network, (CODEX + ["-c", "sandbox_workspace_write.network_access=true"], True),
     (CODEX, True)),
    ("REQ-014", c.check_network, (CODEX, False), (CODEX + ["-c", "sandbox_workspace_write.network_access=true"],
                                                  False)),
    ("REQ-002", p2.check_pi_start, (["--mode", "rpc", "--model", "d/x", "--thinking", "high"], "d/x", "high"),
     (["-p", "--model", "d/x", "--thinking", "high"], "d/x", "high")),
    ("REQ-004", p2.check_pi_start, (["--mode", "rpc", "--model", "d/x", "--thinking", "high"], "d/x", "high"),
     (["--mode", "rpc", "--model", "d/x"], "d/x", "high")),
    ("REQ-006", p2.check_pi_schema_prompt, ([{"stdin": '{"message":"answer with pi_verdict"}'}], "pi_verdict",
                                            {"structured": None, "schema_errors": ("missing",)}),
     ([{"stdin": '{"message":"hi"}'}], "pi_verdict", {"structured": None, "schema_errors": ("missing",)})),
    ("REQ-010", p2.check_paid_api, ({"exit_status": 0, "auth_method": "api"}, {"exit_status": 3}, 0),
     ({"exit_status": 0, "auth_method": "api"}, {"exit_status": 0}, 1)),
    ("REQ-021", p2.check_uc_bridge, ("/usr/bin:/bin", "{}", ["ask: q?", "note: n"], ("q?", "n"), 1),
     ("/nonexistent", None, ["ask: q?"], ("q?", "n"), 0)),
]


@pytest.mark.parametrize("req,check,good,bad", CASES, ids=["%s-%s-%d" % (c[0], c[1].__name__, i)
                                                          for i, c in enumerate(CASES)])
def test_check_accepts_conforming_and_rejects_violating(req, check, good, bad, tmp_path, monkeypatch):
    if check is p2.check_uc_bridge:
        (tmp_path / "uc").write_text("#!/bin/sh\n")
        (tmp_path / "uc").chmod(0o755)
        good = (str(tmp_path),) + good[1:]
    assert check(*good) == []
    found = check(*bad)
    assert found and all(v.startswith("CONTRACT VIOLATION ") for v in found)
    assert any(v.startswith("CONTRACT VIOLATION %s: " % req) for v in found)
