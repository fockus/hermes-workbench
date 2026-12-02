"""One run's lifecycle (REQ-002, REQ-019, REQ-030). One owner signals and reaps: stdin writes and stops never
reap the leader, so its pgid stays pinned until the final group signal; stop is idempotent. The hard
deadline starts at spawn and bounds the first stdin message too; a first message the harness did not take is
a defined failure. The run never blocks on a descendant that keeps stdout open, reads malformed output to
its end, and keeps a bounded, redacted stderr tail for the verdict."""

import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from hr_fakes import alive

from harnessrunner import process
from harnessrunner.adapters import Launch
from harnessrunner.process import Run, collect

SPAWN_AND_EXIT = "(trap '' TERM; exec /bin/sleep 300) & echo $!; exit 0"  # a descendant that ignores SIGTERM


def launch(script: str, stdin: str | None = None) -> Launch:
    return Launch(["/bin/sh", "-c", script], stdin, None, lambda line: None)


def unreaped(pid: int) -> bool:
    if sys.platform == "darwin":
        observed = subprocess.run(
            ["/bin/ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return observed.returncode == 0 and observed.stdout.strip().startswith("Z")
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
    except ChildProcessError:
        return False


@pytest.fixture
def exited_leader(tmp_path):
    """A run whose leader has exited (a zombie, unreaped) while its descendant lives on in the group."""
    run = Run(launch(SPAWN_AND_EXIT), tmp_path, {"PATH": "/usr/bin:/bin"})
    child = int(run.lines.get(timeout=10))
    assert wait_until(lambda: unreaped(run.proc.pid))
    yield run, child
    run.close()
    if alive(child):
        os.kill(child, signal.SIGKILL)


def wait_until(predicate, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        time.sleep(0.02)
    return predicate()


def test_a_stdin_write_never_reaps_the_leader(exited_leader):
    run, child = exited_leader

    delivered = run.write("late steer")

    assert delivered is False and unreaped(run.proc.pid)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin lifecycle")
def test_darwin_exit_probe_keeps_live_child_and_unreaped_leader(tmp_path, monkeypatch):
    run = Run(launch("read line; exit 7"), tmp_path, {"PATH": "/usr/bin:/bin"})
    try:
        with monkeypatch.context() as patch:
            patch.delattr(os, "waitid", raising=False)
            assert run.exited() is False
            assert run.write("end")
            assert wait_until(run.exited)
        assert unreaped(run.proc.pid)
        assert run.proc.returncode is None
        assert run.finish(1) == 7
    finally:
        run.close()


def test_concurrent_stops_and_writes_signal_only_a_pinned_group_and_finish_reaps_last(exited_leader, monkeypatch):
    run, child = exited_leader
    signals, real = [], os.killpg

    def killpg(pgid, sig):
        signals.append((sig, unreaped(run.proc.pid)))
        return real(pgid, sig)

    monkeypatch.setattr(process.os, "killpg", killpg)
    barrier = threading.Barrier(3)
    calls = [run.stop, run.stop, lambda: run.write("x")]
    threads = [threading.Thread(target=lambda c=c: (barrier.wait(), c())) for c in calls]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    pinned_after_stops = unreaped(run.proc.pid)
    run.finish(1)

    assert not any(thread.is_alive() for thread in threads)
    assert pinned_after_stops and signals and all(pinned for _, pinned in signals), signals
    assert run.proc.returncode is not None and not unreaped(run.proc.pid)
    assert wait_until(lambda: not alive(child), 5)


def test_the_hard_deadline_bounds_a_first_message_the_harness_never_reads(tmp_path):
    run = Run(launch("exec /bin/sleep 60", stdin="x" * 1_000_000), tmp_path, {"PATH": "/usr/bin:/bin"}, hard=2)
    started = time.monotonic()
    try:
        run.feed(run.launch.stdin)
        out = collect(run, run.launch, False, None, 2, lambda event: None)
    finally:
        run.close()

    assert out.timed_out and time.monotonic() - started < 2 + 2 * process.STOP_GRACE


def test_a_first_message_the_harness_did_not_take_is_a_defined_failure(tmp_path):
    run = Run(launch("exit 3", stdin="x" * 1_000_000), tmp_path, {"PATH": "/usr/bin:/bin"})
    try:
        run.feed(run.launch.stdin)
        out = collect(run, run.launch, False, None, 30, lambda event: None)
    finally:
        run.close()

    reply, status = out.verdict("/bin/sh")
    assert status == 3 and "did not take its first message" in reply


def test_close_never_waits_for_a_descendant_that_keeps_stdout_open(tmp_path):
    keeper = "import os, time; os.setsid(); time.sleep(30)"
    script = "%s -c '%s' & echo $!; exit 0" % (sys.executable, keeper)
    run = Run(launch(script), tmp_path, {"PATH": "/usr/bin:/bin"})
    started, keeper_pid = time.monotonic(), None
    try:
        keeper_pid = int(run.lines.get(timeout=10))
        collect(run, run.launch, False, 1, 1, lambda event: None)
        run.close()
        took = time.monotonic() - started
    finally:
        if keeper_pid:
            os.kill(keeper_pid, signal.SIGKILL)

    assert took < 1 + 3 * process.STOP_GRACE, took


def test_malformed_output_is_read_to_its_end(tmp_path):
    run = Run(launch("printf 'a\\377\\376b\\n'; exit 0"), tmp_path, {"PATH": "/usr/bin:/bin"})
    lines = []
    try:
        out = collect(run, Launch(run.launch.argv, None, None, lambda line: lines.append(line)), False, 3, 30,
                      lambda event: None)
    finally:
        run.close()

    assert not out.timed_out and out.returncode == 0 and len(lines) == 1


def test_stderr_is_kept_as_a_bounded_redacted_tail(tmp_path):
    canary = "sk-ant-api03-" + "C" * 40
    script = "head -c 100000 /dev/zero | tr '\\0' 'n' >&2; echo >&2; echo 'Request rejected (429) token=%s' >&2; exit 1" % (
        canary)  # the cut lands in the padding word, which is dropped (test_log_masking)
    run = Run(launch(script), tmp_path, {"PATH": "/usr/bin:/bin"})
    try:
        out = collect(run, run.launch, False, 5, 30, lambda event: None)
    finally:
        run.close()

    reply, status = out.verdict("/bin/sh")
    assert status == 1 and "Request rejected (429)" in reply and canary not in reply
    assert len(out.stderr) <= process.STDERR_TAIL


def test_a_rate_limit_reported_only_on_stderr_still_backs_off_and_retries(fake_bin, tmp_path):
    from hr_fakes import FIXTURES
    from hr_steps import FakeClock, make_spec

    from harnessrunner.api import Runner

    first = (FIXTURES / "streams" / "codex" / "normal.jsonl").read_text().splitlines()[0]
    (tmp_path / "no_result.jsonl").write_text(first + "\n")
    fake_bin.install("codex", runs=[{"stream": str(tmp_path / "no_result"), "exit": 1,
                                     "stderr": "ERROR: exceeded retry limit, last status: 429 Too Many Requests"}, {}])
    clock = FakeClock(1_800_000_000)

    result = Runner(clock=clock.clock, sleep=clock.sleep).run_step(make_spec(tmp_path, harness="codex"))

    assert len(fake_bin.runs("codex")) == 2 and 300 <= sum(clock.sleeps) <= 900
    assert result.exit_status == 0, result.reply
