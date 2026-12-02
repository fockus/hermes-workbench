"""A running script stops when its session ends, the executor closes, Hermes interrupts it or the
host dies (REQ-017, REQ-018). Real Monty; the worker of a stopped script is gone afterwards."""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

LOOP = "# codemode: seconds=60\nx = 0\nwhile True:\n    x += 1\n"
REPO = Path(__file__).resolve().parents[2]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def executor(monty):
    from codemode import executor as ex
    from codemode import sdk

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([], {}, {}))
    yield runner
    runner.close()


def start_loop(executor, session: str, **kw) -> SimpleNamespace:
    """Run LOOP on a thread; returns once the script is running, with the worker pid."""
    box = SimpleNamespace(out=None)
    box.thread = threading.Thread(target=lambda: setattr(box, "out", executor.run(session, LOOP, lambda c: [], **kw)),
                                  daemon=True)
    box.thread.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        state = executor._sessions.get(session)
        repl = state.repl if state is not None else None
        if repl is not None and getattr(repl, "pid", None):
            box.pid = repl.pid
            time.sleep(0.2)  # into the loop
            return box
        time.sleep(0.02)
    raise AssertionError("the script did not start")


def test_end_session_stops_a_running_script_without_waiting_for_it(executor):
    box = start_loop(executor, "st-end")

    start = time.monotonic()
    executor.end_session("st-end")
    waited = time.monotonic() - start
    box.thread.join(10)

    assert waited < 2 and not box.thread.is_alive()
    assert "session ended" in box.out.error
    assert gone_within(box.pid, 5)


def test_close_stops_a_running_script(monty):
    from codemode import executor as ex
    from codemode import sdk

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([], {}, {}))
    box = start_loop(runner, "st-close")

    start = time.monotonic()
    runner.close()
    box.thread.join(10)

    assert time.monotonic() - start < 5 and not box.thread.is_alive()
    assert box.out.error and gone_within(box.pid, 5)


def test_interrupt_stops_a_running_script(executor):
    stop = threading.Event()
    box = start_loop(executor, "st-int", interrupted=stop.is_set)

    stop.set()
    box.thread.join(5)
    after = executor.run("st-int", "1 + 1", lambda c: [])

    assert not box.thread.is_alive() and "interrupted" in box.out.error
    assert gone_within(box.pid, 5) and after.value == 2


def test_interrupt_while_the_host_answers_a_call_stops_before_the_next_turn(monty):
    from codemode import executor as ex
    from codemode import sdk

    echo = SimpleNamespace(name="cm_echo", toolset="cm-fake", schema={"description": "echo", "parameters": {}})
    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([echo], {}, {}))
    stop, ran = threading.Event(), []

    def dispatch(calls):
        ran.extend(calls)
        stop.set()  # /stop arrives while the nested call runs
        return [{"ok": 1} for _ in calls]

    try:
        out = runner.run("st-int2", "for i in range(5):\n    await tools.cm_echo()\n1", dispatch, interrupted=stop.is_set)
    finally:
        runner.close()

    assert len(ran) == 1 and "interrupted" in out.error


HOST = """
import os, sys, threading, time
sys.path.insert(0, %(repo)r)
from codemode import deps, executor as ex, sdk
deps.activate()
runner = ex.Executor(deps.status().binary, lambda: sdk.build_sdk([], {}, {}))
threading.Thread(target=lambda: runner.run("host", %(loop)r, lambda c: []), daemon=True).start()
while not (runner._sessions.get("host") and getattr(runner._sessions["host"].repl, "pid", None)):
    time.sleep(0.02)
time.sleep(0.3)
print(runner._sessions["host"].repl.pid, flush=True)
import subprocess
print(subprocess.run(["pgrep", "-P", str(runner._sessions["host"].repl.pid)], capture_output=True,
                     text=True).stdout.split()[0], flush=True)
%(end)s
"""



@pytest.mark.parametrize("ending", ["kill", "exit"])
def test_a_host_that_dies_with_a_running_script_leaves_no_worker(monty, ending):
    """A worker running a script does not read its pipes, so only its wrapper (stopwrap.py), which
    sees its parent change, ends it when the host dies."""
    end = "time.sleep(60)" if ending == "kill" else "os._exit(0)"
    host = subprocess.Popen([sys.executable, "-c", HOST % {"repo": str(REPO), "loop": LOOP, "end": end}],
                            stdout=subprocess.PIPE, text=True)
    try:
        wrapper, worker = int(host.stdout.readline()), int(host.stdout.readline())
        running = alive(worker)
        if ending == "kill":
            os.kill(host.pid, signal.SIGKILL)
        host.wait(20)
    finally:
        if host.poll() is None:
            host.kill()

    assert running and gone_within(worker, 10), "worker %d outlived its host" % worker
    assert gone_within(wrapper, 5)


def test_an_end_session_right_after_admission_stops_the_script(executor):
    class Bridge:
        def __call__(self, calls):
            return []

        def stop_when(self, check):  # bound right after admission, before the first turn
            executor.end_session("st-admit")

    out = executor.run("st-admit", LOOP, Bridge())

    assert "session ended" in out.error and out.seconds < 10
