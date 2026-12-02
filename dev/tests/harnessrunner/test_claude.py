"""Process manager and the Claude Code adapter (REQ-002, REQ-003, REQ-019, REQ-029, REQ-030), driven
through the public Runner against a fake `claude` that replays the recorded stream-json fixtures."""

import json
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest
from hr_fakes import alive
from hr_steps import Background, make_spec, wait_for

from harnessrunner import process
from harnessrunner.api import HarnessRunner, Runner, StepSpec
from harnessrunner.store import SessionStore


@pytest.fixture
def fakes(fake_bin):
    return fake_bin


def spec(tmp_path: Path, **overrides) -> StepSpec:
    return make_spec(tmp_path, **{"task_id": "t-claude", **overrides})


def session_record(task_id: str) -> Path:
    [path] = [p for p in (Path(os.environ["HERMES_HOME"]) / "harness" / "sessions").glob("*.json")
              if json.loads(p.read_text())["task_id"] == task_id]
    return path


def test_runner_is_the_harness_runner_of_the_api():
    assert isinstance(Runner(), HarnessRunner)


def test_claude_run_is_headless_stream_json_and_returns_reply_and_session(fakes, tmp_path):
    fakes.install("claude")

    result = Runner().run_step(spec(tmp_path, model="opus", effort="high"))

    [run] = fakes.runs("claude")
    argv = run["argv"]
    assert argv[:7] == ["-p", "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
                        "--session-id"]
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5" and argv[argv.index("--effort") + 1] == "high"
    [first] = fakes.stdin("claude")
    assert json.loads(first["stdin"]) == {"type": "user", "message": {"role": "user", "content": "Reply with OK"}}
    assert "ANTHROPIC_API_KEY" not in run["env"] and run["cwd"] == str(tmp_path / "project")
    assert (result.reply, result.exit_status, result.session_id) == ("OK", 0, argv[7])
    assert (result.model, result.effort, result.auth_method) == ("claude-opus-5-5", "high", "claude.ai")
    assert result.tokens and result.tokens > 0
    record = session_record("t-claude")
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert json.loads(record.read_text())["session_id"] == result.session_id


def test_claude_fix_round_resumes_the_same_session(fakes, tmp_path):
    fakes.install("claude")
    runner = Runner()
    first = runner.run_step(spec(tmp_path))

    second = runner.run_step(spec(tmp_path, prompt="Fix the failing test", session_id=first.session_id))

    argv = fakes.runs("claude")[1]["argv"]
    assert argv[argv.index("--resume") + 1] == first.session_id and "--session-id" not in argv
    assert second.session_id == first.session_id and second.exit_status == 0


def test_claude_steer_reaches_stdin_within_5_seconds_and_gets_answered(fakes, tmp_path):
    fakes.install("claude", runs=[{"stream": "steered", "hang": 2}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-steer"))
    assert wait_for(lambda: fakes.stdin("claude"))

    sent_at = time.time()
    runner.send("t-steer", "also run the linter", "steer")
    result = bg.join(30)

    steers = [r for r in fakes.stdin("claude") if "also run the linter" in r["stdin"]]
    assert steers and steers[0]["t"] - sent_at <= 5
    assert json.loads(steers[0]["stdin"])["message"]["content"] == "also run the linter"
    assert result.reply == "STEERED" and result.exit_status == 0


def test_a_steer_folded_into_the_running_turn_never_hangs_the_step(fakes, tmp_path):
    fakes.install("claude", runs=[{"hang": 2, "fold": True}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-fold", idle_timeout=None, hard_timeout=None))
    assert wait_for(lambda: fakes.stdin("claude"))

    runner.send("t-fold", "also run the linter", "steer")
    result = bg.join(20)
    if result is None:  # hung: end it so the test run does not keep a fake alive
        runner.stop("t-fold")

    assert any("also run the linter" in r["stdin"] for r in fakes.stdin("claude"))
    assert result is not None and (result.reply, result.exit_status) == ("OK", 0)


def test_an_unattended_step_without_an_idle_timeout_still_ends_when_the_harness_goes_silent(fakes, tmp_path,
                                                                                         monkeypatch):
    monkeypatch.setattr(process, "IDLE_DEFAULT", 1, raising=False)
    fakes.install("claude", runs=[{"silent": 60}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-silent", idle_timeout=None, hard_timeout=None))

    result = bg.join(20)
    if result is None:
        runner.stop("t-silent")

    assert result is not None and result.exit_status == process.EXIT_TIMEOUT and len(fakes.runs("claude")) == 2


def test_silent_claude_step_is_stopped_resumed_once_then_failed(fakes, tmp_path):
    fakes.install("claude", runs=[{"silent": 60}])

    result = Runner().run_step(spec(tmp_path, task_id="t-idle", idle_timeout=1))

    runs = fakes.runs("claude")
    assert len(runs) == 2
    first_session = runs[0]["argv"][runs[0]["argv"].index("--session-id") + 1]
    assert runs[1]["argv"][runs[1]["argv"].index("--resume") + 1] == first_session
    assert result.exit_status != 0 and result.session_id == first_session
    assert wait_for(lambda: not any(alive(r["pid"]) for r in runs), 5)


def test_stop_ends_the_whole_process_tree_within_10_seconds(fakes, tmp_path):
    fakes.install("claude", runs=[{"hang": 120, "spawn_child": True, "ignore_sigterm": True}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-stop", hard_timeout=300))
    assert wait_for(lambda: fakes.runs("claude"))
    [run] = fakes.runs("claude")

    started = time.time()
    runner.stop("t-stop")
    result = bg.join(15)

    assert time.time() - started <= 10
    assert not alive(run["pid"]) and not alive(run["child_pid"])
    assert result.exit_status != 0 and len(fakes.runs("claude")) == 1


def test_stopping_a_stale_record_spares_a_reused_pid_that_runs_the_same_binary(tmp_path):
    other = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)  # took the dead run's pid
    try:
        SessionStore().save("t-stale", state="running", session_id="s-1", pgid=other.pid, binary="sleep",
                            started="Thu Jan  1 00:00:00 2026")

        Runner().stop("t-stale")

        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_hooks_add_env_and_flags_but_never_an_api_key(fakes, tmp_path):
    from harnessrunner.process import Extras

    fakes.install("claude")
    hook = lambda step: Extras(env={"HR_HOOK": step.task_id, "ANTHROPIC_API_KEY": "sk-leak"},  # noqa: E731
                               args=("--mcp-config", str(tmp_path / "mcp.json")))

    Runner(hooks=[hook]).run_step(spec(tmp_path))

    [run] = fakes.runs("claude")
    assert run["env"]["HR_HOOK"] == "t-claude" and "ANTHROPIC_API_KEY" not in run["env"]
    assert run["argv"][run["argv"].index("--mcp-config") + 1] == str(tmp_path / "mcp.json")


def test_stream_is_parsed_into_progress_events_and_the_result(fakes, tmp_path):
    fakes.install("claude", runs=[{"stream": "permission_denied"}])
    seen = []

    result = Runner(observers=[lambda task_id, event: seen.append((task_id, event))]).run_step(spec(tmp_path))

    kinds = [event.kind for _, event in seen]
    assert {task for task, _ in seen} == {"t-claude"} and kinds[-1] == "result"
    assert any(event.kind == "progress" and "Write" in event.text for _, event in seen)
    assert seen[-1][1].text == result.reply and result.reply


def test_claude_with_an_api_key_login_is_not_started(fakes, tmp_path):
    fakes.install("claude", auth={"loggedIn": True, "authMethod": "apiKey"})

    result = Runner().run_step(spec(tmp_path))

    assert fakes.runs("claude") == [] and result.exit_status != 0
    assert "claude auth login" in result.reply and result.auth_method == "apiKey"


def test_claude_appends_the_agent_prompt_with_the_flag_its_capability_check_verified(tmp_path):
    from harnessrunner.adapters import Plan, get_adapter
    from harnessrunner.profiles import load_profile

    (tmp_path / "agent.md").write_text("Review carefully.\n")
    plan = Plan(binary="claude", prompt="go", model=None, effort=None, session_id=None, workdir=tmp_path,
                prompt_file=tmp_path / "agent.md")

    launch = get_adapter("claude-code").launch(plan)

    checked = load_profile("claude-code").capabilities["prompt_append"]["flags"]
    assert [arg for arg in launch.argv if arg.startswith("--append-system-prompt")] == checked
    assert launch.argv[launch.argv.index(checked[0]) + 1] == "Review carefully.\n"
