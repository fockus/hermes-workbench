"""A stop through the record (REQ-030): "stopped" is published only once the group is confirmed gone; a stop that
is interrupted mid-way leaves a record that still counts as live, so the next run is refused while the group
lives and a retried harness_stop finishes the job. A record from before a reboot is never signalled."""

import subprocess

import pytest
from hr_steps import make_spec, wait_for

from harnessrunner import ownership
from harnessrunner.api import Runner
from harnessrunner.store import SessionStore, spec_record


@pytest.fixture
def group():
    proc = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    yield proc
    proc.kill()
    proc.wait()


def stale(group, tmp_path) -> None:
    SessionStore().save("t-step", state="running", generation="g1", session_id="s-1", pgid=group.pid,
                        started=ownership.process_start(group.pid), spec=spec_record(make_spec(tmp_path)))


def test_an_interrupted_stop_never_publishes_stopped_and_a_retry_ends_the_group(group, tmp_path, monkeypatch):
    stale(group, tmp_path)
    stop_group = ownership.stop_group

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(ownership, "stop_group", interrupted)
    with pytest.raises(KeyboardInterrupt):
        Runner().stop("t-step")

    assert group.poll() is None and SessionStore().load("t-step")["state"] != "stopped"
    with pytest.raises(ValueError, match="stop it first"):
        Runner().run_step(make_spec(tmp_path))

    monkeypatch.setattr(ownership, "stop_group", stop_group)
    Runner().stop("t-step")

    assert wait_for(lambda: group.poll() is not None, 10)
    record = SessionStore().load("t-step")
    assert (record["state"], record["pgid"]) == ("stopped", None)


def test_a_group_started_after_the_record_was_written_is_not_signalled(group, tmp_path):
    SessionStore().save("t-step", state="running", generation="g1", session_id="s-1", pgid=group.pid,
                        started="Thu Jan 1 00:00:00 1970", spec=spec_record(make_spec(tmp_path)))

    Runner().stop("t-step")

    record = SessionStore().load("t-step")
    assert group.poll() is None and (record["state"], record["stop_outcome"]) == ("stopped", ownership.NOT_OURS)
