"""The process groups of Pi's detached bash shells (`pi-groups`): the runner ends them with the step, also a group
a shell's child moved to on its own, also after a restart through a stale record — when the record's group was
ours (STOPPED) or the file was written this boot (Pi already exited: GONE), never from a file older than the boot,
whose pgids may name strangers."""

import contextlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
from hr_fakes import alive
from hr_steps import make_spec, wait_for

from harnessrunner import ownership, stale
from harnessrunner.adapters.pi import GROUPS
from harnessrunner.store import SessionStore, harness_dir, spec_record, task_key

# a shell whose child leaves the shell's group for one of its own (Playwright's detached webServer)
SHELL = ("%s -c 'import os, sys, time; os.setsid(); open(sys.argv[1], \"w\").write(str(os.getpid())); "
         "time.sleep(300)' \"$0\" & wait") % sys.executable


@pytest.fixture
def procs():
    started: list[int] = []
    yield started
    for pid in started:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, 9)


def sleeper(procs: list[int]) -> subprocess.Popen:
    proc = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
    procs.append(proc.pid)
    return proc


def test_kill_groups_also_ends_a_group_a_recorded_shells_child_moved_to(procs, tmp_path):
    pid_file = tmp_path / "child.pid"
    shell = subprocess.Popen(["/bin/sh", "-c", SHELL, str(pid_file)], start_new_session=True)
    procs.append(shell.pid)
    assert wait_for(lambda: pid_file.exists() and pid_file.read_text(), 20)
    child = int(pid_file.read_text())
    procs.append(child)
    assert os.getpgid(child) != shell.pid
    groups = tmp_path / GROUPS
    groups.write_text("%d\n" % shell.pid)

    ownership.kill_groups(groups)

    assert wait_for(lambda: shell.poll() is not None, 10) and wait_for(lambda: not alive(child), 10)
    assert not groups.exists()


def test_kill_groups_skips_a_final_line_cut_off_without_its_newline(procs, tmp_path):
    whole, cut = sleeper(procs), sleeper(procs)
    groups = tmp_path / GROUPS
    groups.write_text("%d\n%d" % (whole.pid, cut.pid))

    ownership.kill_groups(groups)

    assert wait_for(lambda: whole.poll() is not None, 10) and cut.poll() is None


def stale_pi(tmp_path: Path, leader: subprocess.Popen, started: str | None = None) -> dict:
    SessionStore().save("t-pi", state="running", generation="g1", session_id="s-1", pgid=leader.pid,
                        started=started or ownership.process_start(leader.pid),
                        spec=spec_record(make_spec(tmp_path, task_id="t-pi", harness="pi")))
    return SessionStore().load("t-pi")


def groups_file(*pgids: int) -> Path:
    path = harness_dir("runs") / task_key("t-pi")
    path.mkdir(parents=True, exist_ok=True)
    (path / GROUPS).write_text("".join("%d\n" % p for p in pgids))
    return path / GROUPS


@pytest.mark.parametrize("stop", [lambda record: stale.stop_record(SessionStore(), "t-pi", record),
                                  lambda record: stale.end_earlier_owner("t-pi", record)], ids=["stop", "resume"])
def test_a_stale_pi_stop_also_ends_its_recorded_shell_groups(procs, tmp_path, stop):
    leader, job = sleeper(procs), sleeper(procs)
    record = stale_pi(tmp_path, leader)
    groups = groups_file(job.pid)

    stop(record)

    assert wait_for(lambda: leader.poll() is not None, 10) and wait_for(lambda: job.poll() is not None, 10)
    assert not groups.exists()


def test_a_stale_pi_record_that_is_not_ours_leaves_the_recorded_groups_alone(procs, tmp_path):
    leader, job = sleeper(procs), sleeper(procs)
    record = stale_pi(tmp_path, leader, started="Thu Jan 1 00:00:00 1970")  # before a reboot: strangers now
    os.utime(groups_file(job.pid), (0, 0))  # written before this boot too

    stale.stop_record(SessionStore(), "t-pi", record)

    assert SessionStore().load("t-pi")["stop_outcome"] == ownership.NOT_OURS
    assert leader.poll() is None and job.poll() is None


@pytest.mark.parametrize("stop", [lambda record: stale.stop_record(SessionStore(), "t-pi", record),
                                  lambda record: stale.end_earlier_owner("t-pi", record)], ids=["stop", "resume"])
def test_a_stale_pi_stop_whose_leader_already_exited_this_boot_still_ends_its_recorded_jobs(procs, tmp_path, stop):
    leader, job = sleeper(procs), sleeper(procs)  # pi exited on stdin EOF; its `npm run dev &` job lives on
    record = stale_pi(tmp_path, leader)
    leader.kill()
    leader.wait()
    groups = groups_file(job.pid)

    stop(record)

    assert ownership.probe(record["pgid"], record["started"]) == ownership.GONE
    assert wait_for(lambda: job.poll() is not None, 10) and not groups.exists()


@pytest.mark.parametrize("found", [ownership.GONE, ownership.NOT_OURS])
def test_a_new_run_over_a_gone_or_foreign_pi_record_ends_the_jobs_it_recorded_this_boot(procs, tmp_path, found):
    leader, job = sleeper(procs), sleeper(procs)  # the runner died; pi exited or its pgid now names a stranger
    record = stale_pi(tmp_path, leader, started=None if found == ownership.GONE else "Thu Jan 1 00:00:00 1970")
    if found == ownership.GONE:
        leader.kill()
        leader.wait()
    groups = groups_file(job.pid)
    assert ownership.probe(record["pgid"], record["started"]) == found

    stale.refuse_earlier_owner("t-pi", record)

    assert wait_for(lambda: job.poll() is not None, 10) and not groups.exists()


def test_a_new_run_over_a_gone_pi_record_leaves_groups_recorded_before_the_boot_alone(procs, tmp_path):
    leader, job = sleeper(procs), sleeper(procs)
    record = stale_pi(tmp_path, leader)
    leader.kill()
    leader.wait()
    os.utime(groups_file(job.pid), (0, 0))

    stale.refuse_earlier_owner("t-pi", record)

    assert job.poll() is None
