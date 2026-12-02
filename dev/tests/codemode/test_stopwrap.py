"""The worker wrapper (stopwrap.py): Monty starts it as its worker binary; it spawns the real
worker and kills it on SIGTERM (Repl.kill) or when its parent, the host, is gone. Real processes;
/bin/sleep stands in for the Monty worker."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WRAPPER = REPO / "codemode" / "stopwrap.py"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and alive(pid):
        time.sleep(0.02)
    return not alive(pid)


def worker_of(wrapper: int) -> int:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        found = subprocess.run(["pgrep", "-P", str(wrapper)], capture_output=True, text=True).stdout.split()
        if found:
            return int(found[0])
        time.sleep(0.02)
    raise AssertionError("the wrapper started no worker")


def test_stopwrap_sigterm_stops_the_worker_before_the_wrapper_exits():
    proc = subprocess.Popen([sys.executable, "-I", "-S", str(WRAPPER), "/bin/sleep", "30"])
    worker = worker_of(proc.pid)

    proc.send_signal(signal.SIGTERM)

    assert proc.wait(10) == 128 + signal.SIGKILL and gone_within(worker, 5)


def test_stopwrap_a_host_that_dies_takes_the_worker_with_it():
    host = subprocess.Popen(
        [sys.executable, "-c", "import subprocess, sys, time\n"
         "p = subprocess.Popen([sys.executable, '-I', '-S', %r, '/bin/sleep', '30'])\n"
         "print(p.pid, flush=True)\ntime.sleep(60)\n" % str(WRAPPER)],
        stdout=subprocess.PIPE, text=True)
    try:
        wrapper = int(host.stdout.readline())
        worker = worker_of(wrapper)
        host.kill()
        host.wait(10)
    finally:
        if host.poll() is None:
            host.kill()

    assert gone_within(worker, 5) and gone_within(wrapper, 5)


def test_stopwrap_a_worker_that_exits_by_itself_ends_the_wrapper_with_its_status():
    proc = subprocess.run([sys.executable, "-I", "-S", str(WRAPPER), "/bin/sh", "-c", "exit 3"], timeout=10)

    assert proc.returncode == 3


def test_stopwrap_launcher_is_a_private_executable_that_runs_the_wrapper():
    import shutil

    from codemode import stopwrap

    path = stopwrap.launcher("/bin/sh")
    try:
        mode, runnable = os.stat(os.path.dirname(path)).st_mode & 0o777, os.access(path, os.X_OK)
        ran = subprocess.run([path, "-c", "exit 4"], timeout=10)
    finally:
        shutil.rmtree(os.path.dirname(path))

    assert mode == 0o700 and runnable and ran.returncode == 4
