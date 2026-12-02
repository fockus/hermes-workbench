"""Pi adapter and guard extension (Task 14: REQ-002, REQ-003, REQ-004, REQ-006, REQ-010), driven through the
public Runner against a fake `pi --mode rpc`; `pi-guard.ts` runs for real in node behind a stub `pi.on`."""

import contextlib
import json
import os
from pathlib import Path

import pytest
from hr_fakes import alive
from hr_steps import Background, make_spec, wait_for

from harnessrunner import guard
from harnessrunner.adapters import Plan
from harnessrunner.adapters.pi import ADAPTER
from harnessrunner.api import Runner, StepSpec

PROFILE = "models:\n  deep: deepseek/deepseek-chat\npaid_api_allowlist:\n  - deepseek\n"


@pytest.fixture
def pi(fake_bin):
    base = Path(os.environ["HERMES_HOME"]) / "harness"
    base.mkdir(parents=True, exist_ok=True)
    (base / "pi.yaml").write_text(PROFILE)
    fake_bin.install("pi")
    return fake_bin


def spec(tmp_path: Path, **overrides) -> StepSpec:
    return make_spec(tmp_path, **{"task_id": "t-pi", "harness": "pi", "model": "deep", **overrides})


def opt(argv: list[str], name: str):
    return argv[argv.index(name) + 1] if name in argv[:-1] else None


def test_pi_runs_rpc_with_model_thinking_tools_and_the_guard_extension_as_api(pi, tmp_path):
    result = Runner().run_step(spec(tmp_path, effort="high"))

    [run] = pi.runs("pi")
    argv = run["argv"]
    assert opt(argv, "--mode") == "rpc"
    assert (opt(argv, "--model"), opt(argv, "--thinking")) == ("deepseek/deepseek-chat", "high")
    assert "write" in opt(argv, "--tools").split(",")
    assert Path(opt(argv, "--extension")) == guard.PI_GUARD and guard.PI_GUARD.is_file()
    rules = json.loads(Path(opt(argv, "--hr-guard-rules")).read_text())
    assert "git push" in rules["commands"] and ".env*" in rules["protected"]
    first = json.loads(pi.stdin("pi")[0]["stdin"])
    assert (first["type"], first["message"]) == ("prompt", "Reply with OK")
    assert (result.reply, result.exit_status, result.auth_method) == ("OK", 0, "api")
    assert result.session_id == opt(argv, "--session-id") and result.tokens == 102


def test_pi_launch_names_the_vetted_provider_right_before_the_model(tmp_path):
    argv = ADAPTER.launch(Plan("pi", "hi", "deepseek/deepseek-chat", None, None, tmp_path)).argv

    at = argv.index("--model")
    assert argv[at - 2:at + 2] == ["--provider", "deepseek", "--model", "deepseek/deepseek-chat"]


def test_pi_read_only_tools_keep_only_the_uc_bridge_mcp_tools_and_a_writer_keeps_all(tmp_path):
    reader, writer = tmp_path / "reader", tmp_path / "writer"
    reader.mkdir()
    writer.mkdir()

    read_tools = opt(list(guard.native_args("pi", True, guard.SECRETS, reader)), "--tools").split(",")
    write_tools = opt(list(guard.native_args("pi", False, guard.SECRETS, writer)), "--tools").split(",")

    assert "mcp__uc__*" in read_tools and "mcp__*" not in read_tools
    assert "mcp__*" in write_tools and "write" in write_tools


def parse(*events: dict) -> list:
    stream = ADAPTER.launch(Plan("pi", "hi", None, None, None, Path("/nonexistent"))).parse
    return [stream(json.dumps(event)) for event in events]


def assistant(stop: str, text: str = "", error: str | None = None) -> dict:
    message = {"role": "assistant", "content": [{"type": "text", "text": text}] if text else [], "stopReason": stop}
    return {"type": "message_end", "message": {**message, **({"errorMessage": error} if error else {})}}


def test_pi_reply_cut_off_by_the_output_limit_is_an_error():
    *_, result = parse(assistant("length", "half an ans"), {"type": "agent_settled", "aborted": False})

    assert result.kind == "result" and result.is_error


def test_pi_prompt_handled_without_a_run_is_an_error_result():
    [result] = parse({"type": "response", "command": "prompt", "success": True, "data": {"disposition": "handled"}})

    assert result.kind == "result" and result.is_error and "without starting a run" in result.text


def test_pi_provider_error_after_partial_text_keeps_both_in_the_reply():
    *_, result = parse(assistant("error", "partial", "429 rate limited"), {"type": "agent_settled"})

    assert result.is_error and "partial" in result.text and "429 rate limited" in result.text


def test_pi_fix_round_passes_the_same_session_id(pi, tmp_path):
    runner = Runner()
    first = runner.run_step(spec(tmp_path))

    second = runner.run_step(spec(tmp_path, session_id=first.session_id, prompt="Fix it"))

    resumed = pi.runs("pi")[1]["argv"]
    assert opt(resumed, "--session") == first.session_id == second.session_id and "--session-id" not in resumed


@pytest.mark.parametrize("session_id", ["abc", "/tmp/x.jsonl", "0b1c2d3e"])
def test_pi_resume_with_a_session_id_that_is_not_a_full_uuid_is_refused_without_a_pi_process(pi, tmp_path,
                                                                                          session_id):
    result = Runner().run_step(spec(tmp_path, session_id=session_id))

    assert result.exit_status != 0 and "full session UUID" in result.reply
    assert pi.runs("pi") == []


def test_pi_steer_reaches_rpc_stdin_while_the_step_runs(pi, tmp_path):
    pi.install("pi", runs=[{"hang": 3}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-pi-steer"))
    wait_for(lambda: pi.stdin("pi"), 20)

    runner.send("t-pi-steer", "look at b.py", "steer")
    result = bg.join(30)

    steers = [json.loads(r["stdin"]) for r in pi.stdin("pi")[1:]]
    assert [(s["type"], s["message"]) for s in steers if s.get("id")] == [("steer", "look at b.py")]
    assert result.exit_status == 0 and len(pi.runs("pi")) == 1


def test_pi_steer_that_pi_refuses_is_reported_to_the_sender(pi, tmp_path):
    pi.install("pi", runs=[{"hang": 3, "refuse_steer": "extension commands cannot be queued"}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-pi-refused"))
    wait_for(lambda: pi.stdin("pi"), 20)

    with pytest.raises(ValueError, match="extension commands cannot be queued"):
        runner.send("t-pi-refused", "/compact", "steer")
    bg.join(30)


def test_pi_stop_sends_abort_on_rpc_stdin_and_ends_the_step(pi, tmp_path):
    pi.install("pi", runs=[{"hang": 30}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-pi-stop"))
    wait_for(lambda: pi.stdin("pi"), 20)

    runner.stop("t-pi-stop")
    result = bg.join(20)

    assert {"type": "abort"} in [json.loads(r["stdin"]) for r in pi.stdin("pi")]
    assert result.exit_status != 0


def test_pi_provider_off_the_allowlist_is_refused_without_a_pi_process(pi, tmp_path):
    result = Runner().run_step(spec(tmp_path, model="moonshot/kimi-k2"))

    assert result.exit_status != 0 and "paid_api_allowlist" in result.reply
    assert pi.runs("pi") == []


def test_pi_schema_goes_into_the_prompt_and_the_answer_is_validated(pi, tmp_path):
    pi.install("pi", stream="schema")
    schema = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"]}

    result = Runner().run_step(spec(tmp_path, output_schema=schema))

    assert '"verdict"' in json.loads(pi.stdin("pi")[0]["stdin"])["message"]
    assert (result.structured, result.schema_errors) == ({"verdict": "pass"}, ())


def test_pi_provider_error_fails_the_step_with_its_error_message(pi, tmp_path):
    pi.install("pi", stream="usage_limit")

    result = Runner().run_step(spec(tmp_path))

    assert result.exit_status != 0 and "exceeded your usage limit" in result.reply


def test_pi_step_end_kills_a_background_job_left_by_a_shell_in_its_own_session(pi, tmp_path):
    pid_file = tmp_path / "bg.pid"
    pi.install("pi", runs=[{"detached_shell": str(pid_file)}])

    result = Runner().run_step(spec(tmp_path))

    pid = int(pid_file.read_text())
    try:
        assert result.exit_status == 0 and wait_for(lambda: not alive(pid), 10)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)
