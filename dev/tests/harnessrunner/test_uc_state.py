"""The `uc fail` marker across a step's life (REQ-021, REQ-029): a resume of the same attempt honours a marker its
harness wrote before the runner went down, a new run starts without one, the marker fails its step once, and its
reason is never read as a usage limit that would start the fallback chain."""

import os
import time
from pathlib import Path

from hr_steps import FakeClock, make_spec

from harnessrunner.api import Runner
from harnessrunner.store import SessionStore, harness_dir, spec_record, task_key


def marker(task: str, reason: str) -> Path:
    path = harness_dir("runs") / task_key(task)
    path.mkdir(parents=True, exist_ok=True)
    (path / "uc-fail").write_text(reason)
    return path / "uc-fail"


def test_a_resume_of_the_same_attempt_honours_a_uc_fail_written_before_the_runner_died(fake_bin, tmp_path):
    fake_bin.install("claude")
    step = make_spec(tmp_path, task_id="t-uc-crash")
    SessionStore().save("t-uc-crash", state="running", generation="g1", session_id="s-1", pgid=None,
                        spec=spec_record(step))
    marker("t-uc-crash", "the build is broken")

    result = Runner().resume("t-uc-crash")

    assert result.exit_status != 0 and "uc fail: the build is broken" in result.reply


def test_a_new_run_starts_without_the_uc_fail_of_an_earlier_run(fake_bin, tmp_path):
    fake_bin.install("claude")
    marker("t-uc-new", "an old reason")

    result = Runner().run_step(make_spec(tmp_path, task_id="t-uc-new"))

    assert (result.reply, result.exit_status) == ("OK", 0)


def test_a_uc_fail_fails_its_step_once_and_a_later_resume_is_not_failed_by_it(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"actions": [["uc", "fail", "flaky network"]]}, {}])
    runner = Runner()

    first = runner.run_step(make_spec(tmp_path, task_id="t-uc-once"))
    second = runner.resume("t-uc-once")

    assert first.exit_status != 0 and "flaky network" in first.reply
    assert (second.reply, second.exit_status) == ("OK", 0)


def test_a_uc_fail_reason_that_reads_like_a_usage_limit_never_starts_the_fallback_chain(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"actions": [["uc", "fail", "You've hit your usage limit"]]}])
    fake_bin.install("codex")
    layer = Path(os.environ["HERMES_HOME"]) / "harness" / "claude-code.yaml"
    layer.parent.mkdir(parents=True, exist_ok=True)
    layer.write_text('fallback_chain:\n  - "codex:gpt-5.6-sol"\n')
    clock = FakeClock(time.time())

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path, task_id="t-uc-limit"))

    assert result.exit_status != 0 and result.reply.startswith("uc fail: ")
    assert fake_bin.runs("codex") == [] and clock.sleeps == []
