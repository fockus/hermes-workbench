"""scripts/hermes-pytest.sh and signals: cancelling a repair, and the dispositions and mask pytest inherits."""
import fcntl
import json
import signal
import subprocess
import textwrap
import time

import pytest
from rt_support import (HERMES_PYTEST_SH, PYTEST_TIMEOUT, REPO, SCRIPTS, alive, clean_env, kill_fake_pip,
                        published_copy, runtime_command_json, slow_pip_python, start, trivial_test_file, wait_for)


def leftovers(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("cache") and p.name != "cache.lock")


def signals_seen(mark):
    return mark.read_text().split() if mark.exists() else []


def lock_is_free(cache):
    with open(f"{cache}.lock", "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def cancel_during_install(tmp_path, runtime_python, signum, mode="normal"):
    """Start a cold-cache run whose pip hangs, send *signum* once pip runs; (rc, pip alive after, log)."""
    wrapper, _, pid_file = slow_pip_python(tmp_path, runtime_python, mode)
    env = clean_env(HERMES_PYTEST_CACHE=str(tmp_path / "cache"), HERMES_PYTHON=str(wrapper))
    log = tmp_path / "cancelled.log"
    # output to a file: a pip left running must not hold the test's pipes open
    with open(log, "w") as out:
        proc = start(["-q", "-p", "no:cacheprovider", trivial_test_file(tmp_path)], env, stdout=out,
                     stderr=subprocess.STDOUT)
        try:
            wait_for(pid_file.exists, [proc], what="pip starting")
            pip_pid = int(pid_file.read_text())
            proc.send_signal(signum)
            rc = proc.wait(timeout=60)
            return rc, alive(pip_pid), log.read_text()
        finally:
            proc.kill()
            kill_fake_pip(pid_file)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_hermes_pytest_signal_during_install_forwarded_to_pip_and_staging_cleaned(hermes_runtime, tmp_path, signum):
    rc, pip_survived, log = cancel_during_install(tmp_path, hermes_runtime["python"], signum)

    assert rc == 128 + signum, log
    assert signals_seen(tmp_path / "pip-signals") == [str(int(signum))], "pip did not get the received signal"
    assert not pip_survived
    assert leftovers(tmp_path) == [], leftovers(tmp_path)


def test_hermes_pytest_cancel_kills_a_pip_ignoring_the_signal_and_frees_the_lock(hermes_runtime, tmp_path):
    began = time.monotonic()
    rc, pip_survived, log = cancel_during_install(tmp_path, hermes_runtime["python"], signal.SIGTERM, "stubborn")

    assert rc == 128 + signal.SIGTERM, log
    assert time.monotonic() - began < 60
    assert signals_seen(tmp_path / "pip-signals") == [str(int(signal.SIGTERM))]
    assert not pip_survived
    assert lock_is_free(tmp_path / "cache")
    assert leftovers(tmp_path) == [], leftovers(tmp_path)


# Runs hermes_pytest_cache.main with a SIGTERM that arrives while pip is being created: right after
# the child exists, before the parent has returned from Popen.
SPAWN_DRIVER = """
import os, signal, subprocess, sys
sys.path.insert(0, sys.argv[1])
import hermes_pytest_cache

class SignalledAtSpawn(subprocess.Popen):
    def __init__(self, args, *rest, **kwargs):
        super().__init__(args, *rest, **kwargs)
        if "pip" in args:
            os.kill(os.getpid(), signal.SIGTERM)

subprocess.Popen = SignalledAtSpawn
sys.exit(hermes_pytest_cache.main(sys.argv[2:]))
"""


def test_hermes_pytest_cancel_while_pip_is_created_stops_pip(hermes_runtime, tmp_path):
    wrapper, mark, pid_file = slow_pip_python(tmp_path, hermes_runtime["python"])
    driver = tmp_path / "driver.py"
    driver.write_text(SPAWN_DRIVER)
    launch = [str(wrapper), "-I", str(SCRIPTS / "hermes_runner.py"), runtime_command_json().strip(), str(REPO),
              "-m", "pytest", "-q", str(trivial_test_file(tmp_path))]
    cache, log = tmp_path / "cache", tmp_path / "driver.log"
    try:
        with open(log, "w") as out:  # not pipes: an orphaned pip would hold them open
            proc = subprocess.run([hermes_runtime["python"], "-I", driver, SCRIPTS, cache,
                                   SCRIPTS / "hermes-pytest-requirements.txt", "--", *launch],
                                  stdout=out, stderr=subprocess.STDOUT, timeout=60)
        time.sleep(1.5)  # an orphaned pip has started and written its pid by now
        pip_left = pid_file.exists() and alive(int(pid_file.read_text()))
    finally:
        kill_fake_pip(pid_file)

    assert proc.returncode == 128 + signal.SIGTERM, log.read_text()
    assert not pip_left, "pip outlived the cancelled repair"
    assert leftovers(tmp_path) == [], leftovers(tmp_path)


SIGNAL_REPORT_TEST = """
import json, os, signal

def test_report():
    with open(os.environ["RT_REPORT"], "w") as fh:
        json.dump({"hup_ignored": signal.getsignal(signal.SIGHUP) == signal.SIG_IGN,
                   "hup_blocked": signal.SIGHUP in signal.pthread_sigmask(signal.SIG_BLOCK, [])}, fh)
"""


def run_with_inherited_signals(tmp_path, cache, preexec):
    test_file = tmp_path / "test_report.py"
    test_file.write_text(textwrap.dedent(SIGNAL_REPORT_TEST))
    report = tmp_path / "report.json"
    proc = subprocess.run(["bash", str(HERMES_PYTEST_SH), "-q", "-p", "no:cacheprovider", str(test_file)], cwd=REPO,
                          env=clean_env(HERMES_PYTEST_CACHE=str(cache), RT_REPORT=str(report)), preexec_fn=preexec,
                          capture_output=True, text=True, timeout=PYTEST_TIMEOUT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(report.read_text())


def test_hermes_pytest_warm_launch_under_nohup_keeps_sighup_ignored(hermes_runtime, tmp_path, warm_install):
    cache, _ = published_copy(warm_install, tmp_path)

    seen = run_with_inherited_signals(tmp_path, cache, lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))

    assert seen["hup_ignored"], seen


def test_hermes_pytest_repair_keeps_an_initially_blocked_signal_blocked(hermes_runtime, tmp_path):
    seen = run_with_inherited_signals(tmp_path, tmp_path / "cache",
                                      lambda: signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP}))

    assert seen["hup_blocked"], seen
