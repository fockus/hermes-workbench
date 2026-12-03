"""Record ownership (REQ-029, REQ-030): an attempt refused before any launch leaves no record that blocks the next
run; stop transitions compare-and-set the record they read; a stop recorded right before the spawn launches
nothing."""

import pytest
from hr_steps import make_spec

from harnessrunner import ownership
from harnessrunner import stale
from harnessrunner.adapters import claude as claude_adapter
from harnessrunner.api import Runner
from harnessrunner.process import EXIT_STOPPED
from harnessrunner.store import SessionStore


def test_a_refused_launch_leaves_no_record_that_blocks_the_next_run(fake_bin, tmp_path):
    fake_bin.install("claude", auth={"loggedIn": False})
    step = make_spec(tmp_path)

    first = Runner().run_step(step)
    second = Runner().run_step(step)

    assert first.exit_status != 0 and second.exit_status != 0 and fake_bin.runs("claude") == []
    assert SessionStore().load("t-step")["state"] == "failed"


def test_a_stale_stop_never_overwrites_a_newer_generation(monkeypatch):
    SessionStore().save("t-step", state="running", generation="g1", pgid=4242, started="x")

    def newer_owner(task, record):  # another Hermes took the step over while this stop was signalling
        SessionStore().save(task, state="running", generation="g2", pgid=5353)
        return ownership.GONE
    monkeypatch.setattr(stale, "stop_recorded", newer_owner)

    with pytest.raises(ValueError, match="changed"):
        Runner().stop("t-step")

    record = SessionStore().load("t-step")
    assert (record["generation"], record["state"], record["pgid"]) == ("g2", "running", 5353)


def test_a_stop_recorded_right_before_the_spawn_launches_nothing(fake_bin, tmp_path, monkeypatch):
    fake_bin.install("claude")
    launch = claude_adapter.ADAPTER.launch

    def stop_meanwhile(plan):  # the record was stopped by another process after the running write
        SessionStore().save("t-step", state="stopped")
        return launch(plan)
    monkeypatch.setattr(claude_adapter.ADAPTER, "launch", stop_meanwhile)

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status == EXIT_STOPPED and fake_bin.runs("claude") == []
