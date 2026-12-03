"""Process control under faults (REQ-019, REQ-029, REQ-030): a stale record is signalled only with positive
evidence that its group is ours; stdin writes never hold the runner; the hard timeout holds while output
flows; a launch that breaks after spawn still cleans up, runs the guard and writes one ledger line."""

import json
import select
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from hr_fakes import alive
from hr_steps import Background, make_spec, wait_for

from harnessrunner import ownership, process
from harnessrunner.adapters import claude as claude_adapter
from harnessrunner.api import Runner
from harnessrunner.process import EXIT_STOPPED, EXIT_TIMEOUT
from harnessrunner.store import SessionStore


@pytest.fixture
def group():
    proc = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    yield proc
    proc.kill()
    proc.wait()


@pytest.mark.parametrize("ps", [subprocess.CompletedProcess([], 1, "", "ps: failed"),
                                subprocess.CompletedProcess([], 0, "", "")], ids=["failed-ps", "empty-ps"])
def test_a_stale_record_is_never_signalled_when_ps_cannot_prove_ownership(group, monkeypatch, ps):
    SessionStore().save("t-stale", state="running", session_id="s-1", pgid=group.pid,
                        started=ownership.process_start(group.pid))
    monkeypatch.setattr(ownership, "subprocess", SimpleNamespace(run=lambda *a, **k: ps, TimeoutExpired=TimeoutError))

    with pytest.raises(ValueError, match="ownership unverifiable"):
        Runner().stop("t-stale")

    assert group.poll() is None and SessionStore().load("t-stale")["state"] == "running"


def test_a_stale_record_whose_group_is_proven_ours_is_stopped(group):
    SessionStore().save("t-stale", state="running", session_id="s-1", pgid=group.pid,
                        started=ownership.process_start(group.pid))

    Runner().stop("t-stale")

    assert wait_for(lambda: group.poll() is not None, 10)
    assert SessionStore().load("t-stale")["state"] == "stopped"


def test_stop_ends_a_step_whose_harness_never_reads_its_large_first_prompt(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"no_stdin": 120}])
    runner = Runner()
    bg = Background(runner.run_step, make_spec(tmp_path, task_id="t-full", prompt="x" * 1_000_000))
    assert wait_for(lambda: fake_bin.runs("claude"))

    runner.stop("t-full")

    result = bg.join(15)
    assert result is not None and result.exit_status == EXIT_STOPPED
    assert not alive(fake_bin.runs("claude")[0]["pid"])


def test_stop_is_not_held_up_by_a_steer_the_harness_does_not_read(fake_bin, tmp_path, monkeypatch):
    fake_bin.install("claude", runs=[{"no_stdin": 120}])
    blocked, real = threading.Event(), select.select

    def watched(rlist, wlist, xlist, timeout=None):
        ready = real(rlist, wlist, xlist, timeout)
        if wlist and not ready[1]:
            blocked.set()  # a stdin write met backpressure: the pipe is full
        return ready

    monkeypatch.setattr(process, "select", SimpleNamespace(select=watched))
    runner = Runner()
    bg = Background(runner.run_step, make_spec(tmp_path, task_id="t-steer"))
    assert wait_for(lambda: fake_bin.runs("claude"))
    steer = Background(runner.send, "t-steer", "y" * 1_000_000, "steer")
    assert blocked.wait(20)

    stopper = Background(runner.stop, "t-steer")

    stopper.join(10)
    assert not stopper.thread.is_alive()
    result = bg.join(15)
    assert result is not None and result.exit_status == EXIT_STOPPED
    steer.join(10)  # re-raises anything the send raised
    assert not steer.thread.is_alive()


def test_the_hard_timeout_ends_a_harness_that_never_stops_printing(fake_bin, tmp_path):
    fake_bin.install("claude", runs=[{"flood": 40}])

    bg = Background(Runner().run_step, make_spec(tmp_path, task_id="t-flood", hard_timeout=2))

    result = bg.join(25)
    assert result is not None and result.exit_status == EXIT_TIMEOUT
    assert wait_for(lambda: not any(alive(r["pid"]) for r in fake_bin.runs("claude")), 10)


def test_a_descendant_that_outlives_the_harness_is_ended_with_the_step(fake_bin, tmp_path):
    late = tmp_path / "late.txt"
    fake_bin.install("claude", runs=[{"late_write": [str(late), 2]}])

    result = Runner().run_step(make_spec(tmp_path, task_id="t-late"))

    time.sleep(3)
    assert result.exit_status == 0 and not late.exists()


def ledger(isolated_home, task: str) -> list[dict]:
    path = isolated_home / ".hermes" / "harness" / "ledger.jsonl"
    lines = path.read_text().splitlines() if path.exists() else []
    return [record for record in map(json.loads, lines) if record["task_id"] == task]


def test_a_parser_error_after_spawn_still_cleans_up_guards_and_writes_one_ledger_line(fake_bin, tmp_path,
                                                                                     monkeypatch, isolated_home):
    fake_bin.install("claude", runs=[{"spawn_child": True, "actions": [["write", "README.md", "changed\n"]]}])
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "README.md").write_text("project\n")

    def broken(line):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(claude_adapter, "parse", broken)

    result = Runner().run_step(make_spec(tmp_path, task_id="t-broken", read_only=True))

    [run] = fake_bin.runs("claude")
    assert result.exit_status != 0 and "parser bug" in result.reply and "guard:" in result.reply
    assert wait_for(lambda: not alive(run["pid"]) and not alive(run["child_pid"]), 10)
    assert len(ledger(isolated_home, "t-broken")) == 1
    assert SessionStore().load("t-broken")["state"] == "failed"


def test_a_group_that_cannot_be_signalled_keeps_its_record_and_the_stop_fails(group, monkeypatch):
    SessionStore().save("t-stale", state="running", session_id="s-1", pgid=group.pid,
                        started=ownership.process_start(group.pid))

    def refused(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(ownership.os, "killpg", refused)
    monkeypatch.setattr(ownership, "STOP_GRACE", 0.2)

    with pytest.raises(ValueError, match="did not end"):
        Runner().stop("t-stale")

    record = SessionStore().load("t-stale")
    assert group.poll() is None and (record["state"], record["pgid"]) == ("running", group.pid)
