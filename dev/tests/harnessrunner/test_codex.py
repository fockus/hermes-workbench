"""Codex adapter (REQ-002, REQ-003, REQ-014) through the public Runner against a fake `codex` that
replays the recorded `codex exec --json` fixtures."""

import time

import pytest
from hr_fakes import FIXTURES, alive
from hr_steps import Background, git, make_spec, opt, unknown_error_stream, wait_for

from harnessrunner.api import Runner, StepSpec

THREAD = "01a1f5ee-2ad0-7832-9c1e-13ccd4db8ce2"  # thread id of the recorded normal and resume streams


def spec(tmp_path, **overrides) -> StepSpec:
    return make_spec(tmp_path, **{"task_id": "t-codex", "harness": "codex", **overrides})


def config(argv: list[str]) -> dict:
    return dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv[:-1]) if a == "-c")


def test_codex_run_carries_model_effort_sandbox_and_cwd(fake_bin, tmp_path):
    fake_bin.install("codex")

    result = Runner().run_step(spec(tmp_path, model="gpt-5.6-sol", effort="xhigh"))

    [run] = fake_bin.runs("codex")
    argv = run["argv"]
    assert argv[:2] == ["exec", "--json"] and argv[-2:] == ["--", "Reply with OK"]
    assert opt(argv, "-m") == "gpt-5.6-sol" and config(argv)["model_reasoning_effort"] == "xhigh"
    assert opt(argv, "-s") == "workspace-write" and opt(argv, "-C") == str(tmp_path / "project")
    assert opt(argv, "-o") and "OPENAI_API_KEY" not in run["env"]
    assert (result.reply, result.session_id, result.exit_status) == ("OK", THREAD, 0)
    assert (result.model, result.effort, result.auth_method) == ("gpt-5.6-sol", "xhigh", "chatgpt")
    assert result.tokens and result.tokens > 0


def test_read_only_codex_step_runs_in_the_read_only_sandbox(fake_bin, tmp_path):
    fake_bin.install("codex")

    Runner().run_step(spec(tmp_path, read_only=True))

    assert opt(fake_bin.runs("codex")[0]["argv"], "-s") == "read-only"


@pytest.mark.parametrize("network", [True, False])
def test_network_is_on_only_for_a_network_step(fake_bin, tmp_path, network):
    fake_bin.install("codex")

    Runner().run_step(spec(tmp_path, network=network))

    argv = fake_bin.runs("codex")[0]["argv"]
    assert config(argv)["sandbox_workspace_write.network_access"] == ("true" if network else "false")


def test_codex_outside_a_git_repo_skips_its_repo_check_and_inside_one_keeps_it(fake_bin, tmp_path):
    fake_bin.install("codex", runs=[{}, {"stream": "resume_steer"}, {}])
    runner = Runner()
    first = runner.run_step(spec(tmp_path, task_id="t-plain"))
    runner.run_step(spec(tmp_path, task_id="t-plain", session_id=first.session_id, prompt="Fix"))
    git(tmp_path / "project", "init", "-q")

    runner.run_step(spec(tmp_path, task_id="t-git"))

    plain, resumed, in_git = (run["argv"] for run in fake_bin.runs("codex"))
    for page in ("codex_exec", "codex_exec_resume"):  # the recorded CLI has the flag on both commands
        assert "--skip-git-repo-check" in (FIXTURES / "help" / (page + ".txt")).read_text()
    assert "--skip-git-repo-check" in plain[:plain.index("--")] and "--skip-git-repo-check" in resumed
    assert "--skip-git-repo-check" not in in_git


def test_codex_fix_round_resumes_the_thread_and_keeps_the_session_id(fake_bin, tmp_path):
    fake_bin.install("codex", runs=[{}, {"stream": "resume_steer"}])
    runner = Runner()
    first = runner.run_step(spec(tmp_path, model="gpt-5.6-sol", effort="low"))

    second = runner.run_step(spec(tmp_path, prompt="Fix the lint error", session_id=first.session_id,
                                  model="gpt-5.6-sol", effort="low"))

    argv = fake_bin.runs("codex")[1]["argv"]
    assert argv[:3] == ["exec", "resume", first.session_id] and argv[-2:] == ["--", "Fix the lint error"]
    assert config(argv)["sandbox_mode"] == "workspace-write" and "-s" not in argv and "-C" not in argv
    assert opt(argv, "-m") == "gpt-5.6-sol" and config(argv)["model_reasoning_effort"] == "low"
    assert second.session_id == first.session_id and second.reply == "STEERED"


def test_a_message_sent_during_a_codex_run_arrives_through_resume_after_it(fake_bin, tmp_path):
    fake_bin.install("codex", runs=[{"hang": 2}, {"stream": "resume_steer"}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-queue"))
    assert wait_for(lambda: fake_bin.runs("codex"))

    runner.send("t-queue", "also cover the empty input", "steer")
    result = bg.join(30)

    first, second = fake_bin.runs("codex")
    assert second["t"] >= first["t"] + 2  # delivered only after the first run ended
    assert second["argv"][:3] == ["exec", "resume", THREAD]
    assert second["argv"][-1] == "also cover the empty input"
    assert result.reply == "STEERED" and result.session_id == THREAD and result.exit_status == 0


def test_interrupt_stops_the_codex_run_and_resumes_with_the_text(fake_bin, tmp_path):
    fake_bin.install("codex", runs=[{"hang": 60}, {"stream": "resume_steer"}])
    runner = Runner()
    bg = Background(runner.run_step, spec(tmp_path, task_id="t-interrupt"))
    assert wait_for(lambda: fake_bin.runs("codex"))
    started = time.time()

    runner.send("t-interrupt", "stop and fix the import first", "interrupt")
    result = bg.join(30)

    first, second = fake_bin.runs("codex")
    assert time.time() - started < 15 and not alive(first["pid"])
    assert second["argv"][-1] == "stop and fix the import first" and result.reply == "STEERED"


def test_a_failed_codex_turn_is_a_failed_step_with_its_error(fake_bin, tmp_path):
    fake_bin.install("codex", runs=[{"stream": unknown_error_stream(tmp_path), "exit": 1}])

    result = Runner().run_step(spec(tmp_path))

    assert result.exit_status != 0 and "internal server error" in result.reply
