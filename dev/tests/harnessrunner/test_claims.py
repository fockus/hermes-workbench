"""One owner per step across Runners and processes (REQ-029, REQ-030), and a pause that survives a restart
(REQ-016). A step is claimed in HERMES_HOME while it runs, so another Runner can neither run nor resume it
(and never kills a live owner's harness); after a real parent restart the orphan is stopped and the step
resumed. A pause records the attempt it will resume, its session and its deadline in one write; a restarted
Runner waits for that deadline on its own clock, and a stop from anywhere cancels the pause."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from hr_fakes import alive
from hr_steps import Background, FakeClock, make_spec, opt, wait_for

from harnessrunner import limits
from harnessrunner.api import Runner
from harnessrunner.process import EXIT_STOPPED
from harnessrunner.store import SessionStore

CLAUDE_RESET = 1795240800  # resetsAt of claude/usage_limit.jsonl; codex/usage_limit.jsonl resets 22500 s later
PARENT = """
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
from hr_steps import make_spec
from pathlib import Path
from harnessrunner.api import Runner
Runner().run_step(make_spec(Path(sys.argv[2]), task_id="t-restart"))
"""


class Crash(BaseException):
    """Hermes dies mid-pause: nothing after the sleep runs, no finally of the step records anything."""


def layer(harness: str, text: str) -> None:
    path = Path(os.environ["HERMES_HOME"]) / "harness" / (harness + ".yaml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_another_runner_can_neither_run_nor_resume_a_live_step_nor_kill_its_harness(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"hang": 60}])
    owner = Runner()
    bg = Background(owner.run_step, make_spec(tmp_path, task_id="t-live"))
    assert wait_for(lambda: fake_bin.runs("claude"))
    [run] = fake_bin.runs("claude")

    with pytest.raises(ValueError, match="running"):
        Runner().resume("t-live")
    with pytest.raises(ValueError, match="running"):
        Runner().run_step(make_spec(tmp_path, task_id="t-live"))

    assert alive(run["pid"]) and len(fake_bin.runs("claude")) == 1
    owner.stop("t-live")
    assert bg.join(15) is not None


def test_after_a_real_parent_restart_the_orphan_is_stopped_and_the_step_resumed(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"hang": 120}, {}])
    parent = subprocess.Popen([sys.executable, "-I", "-c", PARENT, json.dumps(sys.path), str(tmp_path)],
                              start_new_session=True)
    try:
        assert wait_for(lambda: fake_bin.runs("claude") and SessionStore().load("t-restart").get("started"), 30)
        [orphan] = fake_bin.runs("claude")
        os.killpg(parent.pid, signal.SIGKILL)  # Hermes dies; its harness, in its own group, lives on
        parent.wait(10)
        assert alive(orphan["pid"])

        result = Runner().resume("t-restart")
    finally:
        if parent.poll() is None:
            os.killpg(parent.pid, signal.SIGKILL)

    resumed = fake_bin.runs("claude")[1]["argv"]
    assert opt(resumed, "--resume") == opt(orphan["argv"], "--session-id") and result.exit_status == 0
    assert wait_for(lambda: not alive(orphan["pid"]), 10)


def paused_by_a_crash(fake_bin, tmp_path):
    """Claude and then its fallback Codex hit usage limits; Claude resets first. Hermes dies in the pause."""
    fake_bin.install("claude", runs=[{"stream": "usage_limit"}, {}])
    fake_bin.install("codex", runs=[{"stream": "usage_limit"}])
    layer("claude-code", 'fallback_chain:\n  - "codex:gpt-b"\n')
    clock = FakeClock(CLAUDE_RESET - 3600)

    def crash(seconds):
        raise Crash()

    with pytest.raises(Crash):
        Runner(clock=clock.clock, sleep=crash).run_step(make_spec(tmp_path))
    return clock


def test_a_restarted_runner_waits_for_the_earliest_reset_and_resumes_that_attempts_session(fake_bin, tmp_path):
    clock = paused_by_a_crash(fake_bin, tmp_path)
    claude_session = opt(fake_bin.runs("claude")[0]["argv"], "--session-id")

    result = Runner(clock=clock.clock, sleep=clock.sleep).resume("t-step")

    assert len(fake_bin.runs("codex")) == 1
    assert opt(fake_bin.runs("claude")[1]["argv"], "--resume") == claude_session
    assert clock.now >= CLAUDE_RESET + limits.RESET_MARGIN and sum(clock.sleeps) < 3600 + 2 * limits.RESET_MARGIN
    assert (result.exit_status, result.harness, result.session_id) == (0, "claude-code", claude_session)


def test_a_stop_cancels_a_pause_left_by_a_dead_runner(fake_bin, tmp_path):
    paused_by_a_crash(fake_bin, tmp_path)
    assert SessionStore().load("t-step")["state"] == "paused"

    Runner().stop("t-step")

    assert SessionStore().load("t-step")["state"] == "stopped"


def test_a_stop_from_another_runner_ends_a_live_pause(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"stream": "usage_limit"}, {}])
    clock = FakeClock(CLAUDE_RESET - 3600)

    def slow_sleep(seconds):
        clock.sleep(seconds)
        time.sleep(0.01)

    bg = Background(Runner(clock=clock.clock, sleep=slow_sleep).run_step, make_spec(tmp_path))
    assert wait_for(lambda: (SessionStore().load("t-step") or {}).get("state") == "paused")

    Runner().stop("t-step")

    result = bg.join(10)
    assert result is not None and result.exit_status == EXIT_STOPPED and len(fake_bin.runs("claude")) == 1


def test_a_broken_pi_profile_does_not_touch_a_step_whose_chain_never_names_pi(fake_bin, tmp_path):
    fake_bin.install("claude")
    layer("pi", "binary: [\n")

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status == 0, result.reply


def test_after_a_real_parent_crash_a_fresh_run_step_is_refused_while_the_orphan_lives(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"hang": 120}, {}])
    parent = subprocess.Popen([sys.executable, "-I", "-c", PARENT, json.dumps(sys.path), str(tmp_path)],
                              start_new_session=True)
    try:
        assert wait_for(lambda: fake_bin.runs("claude") and SessionStore().load("t-restart").get("started"), 30)
        [orphan] = fake_bin.runs("claude")
        os.killpg(parent.pid, signal.SIGKILL)
        parent.wait(10)

        with pytest.raises(ValueError, match="still running|earlier owner"):
            Runner().run_step(make_spec(tmp_path, task_id="t-restart"))

        assert alive(orphan["pid"]) and len(fake_bin.runs("claude")) == 1
        Runner().stop("t-restart")
        assert wait_for(lambda: not alive(orphan["pid"]), 10)
    finally:
        if parent.poll() is None:
            os.killpg(parent.pid, signal.SIGKILL)


def test_an_unused_pi_fallback_with_a_broken_profile_does_not_touch_a_successful_step(fake_bin, tmp_path):
    fake_bin.install("claude")
    layer("claude-code", 'fallback_chain:\n  - "pi:deepseek/deepseek-chat"\n')
    layer("pi", "binary: [\n")

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status == 0, result.reply


def limited_twice(fake_bin):
    """Claude, then its fallback Codex, hit usage limits; after the pause Claude hits its limit once more."""
    fake_bin.install("claude", runs=[{"stream": "usage_limit"}, {"stream": "usage_limit"}, {}])
    fake_bin.install("codex", runs=[{"stream": "usage_limit"}, {}])
    layer("claude-code", 'fallback_chain:\n  - "codex:gpt-b"\n')


def outcome(fake_bin, result):
    return (result.exit_status, result.harness, len(fake_bin.runs("claude")), len(fake_bin.runs("codex")),
            result.fallback_used, result.tokens)


def test_a_restarted_pause_continues_the_route_like_an_uninterrupted_one(fake_bin, tmp_path):
    limited_twice(fake_bin)
    clock = FakeClock(CLAUDE_RESET - 3600)
    uninterrupted = outcome(fake_bin, Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path)))
    for name in ("claude", "codex"):
        for leftover in fake_bin.dir.glob(name + ".*"):
            if leftover.suffix in (".jsonl", ".runs"):
                leftover.unlink()
    limited_twice(fake_bin)
    clock = FakeClock(CLAUDE_RESET - 3600)

    def crash(seconds):
        raise Crash()

    with pytest.raises(Crash):
        Runner(clock=clock.clock, sleep=crash).run_step(make_spec(tmp_path, task_id="t-again"))
    restarted = outcome(fake_bin, Runner(clock=clock.clock, sleep=clock.sleep).resume("t-again"))

    assert restarted == uninterrupted and uninterrupted[:4] == (0, "claude-code", 3, 1)
