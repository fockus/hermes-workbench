"""scripts/hermes-pytest.sh under concurrency: two cold runs serialise on the repair lock; a killed holder frees it."""
import contextlib
import json
import os
import shutil
import subprocess
import time

from rt_support import (clean_env, finish, kill_fake_pip, shell_script, slow_pip_python, start, trivial_test_file,
                        wait_for, where_test_file)


def lock_holders(lock):
    """Pids that have *lock* open (a run opens it right before it waits for the flock)."""
    proc = subprocess.run(["lsof", "-t", str(lock)], capture_output=True, text=True, timeout=30)
    return {int(pid) for pid in proc.stdout.split()}


def test_hermes_pytest_second_cold_run_waits_for_the_first_install_and_reuses_it(hermes_runtime, tmp_path):
    assert shutil.which("lsof"), "lsof is needed to see the second run waiting on the repair lock"
    cache, gate, calls = tmp_path / "cache", tmp_path / "gate", tmp_path / "pip-calls"
    # Every pip run is logged; the first one is held before it installs anything, so nothing is published yet.
    wrapper = shell_script(tmp_path / "python-wrapper", f"""
        case " $* " in
          *" -m pip "*)
            echo pip >> "{calls}"
            : > "{tmp_path / "pip-started"}"
            while [ ! -e "{gate}" ]; do sleep 0.05; done ;;
        esac
        exec "{hermes_runtime["python"]}" "$@"
    """)
    env = clean_env(HERMES_PYTEST_CACHE=str(cache), HERMES_PYTHON=str(wrapper))
    reports = {name: tmp_path / name / "seen.json" for name in "ab"}
    for report in reports.values():
        report.parent.mkdir()
    procs = []
    try:
        procs.append(start(["-q", "-p", "no:cacheprovider", where_test_file(reports["a"].parent, reports["a"])], env))
        wait_for((tmp_path / "pip-started").exists, procs, what="A installing")
        procs.append(start(["-q", "-p", "no:cacheprovider", where_test_file(reports["b"].parent, reports["b"])], env))
        wait_for(lambda: procs[1].pid in lock_holders(f"{cache}.lock"), procs, what="B reaching the repair lock")
        time.sleep(1.5)  # an unserialised B would have started its own pip by now
        assert calls.read_text().split() == ["pip"], "B installed while A held the repair"
        gate.touch()
        results = [finish(proc) for proc in procs]
    finally:
        gate.touch()
        for proc in procs:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    assert all(rc == 0 for rc, _ in results), results
    assert calls.read_text().split() == ["pip"]
    ran_from = {json.loads(report.read_text())["file"] for report in reports.values()}
    assert ran_from == {os.path.join(os.path.realpath(cache), "pytest", "__init__.py")}, ran_from


def test_hermes_pytest_lock_of_a_killed_installer_does_not_block_the_next_run(hermes_runtime, tmp_path):
    wrapper, _, pid_file = slow_pip_python(tmp_path, hermes_runtime["python"])
    cache = tmp_path / "cache"
    env = clean_env(HERMES_PYTEST_CACHE=str(cache))
    killed = start(["-q", trivial_test_file(tmp_path)], dict(env, HERMES_PYTHON=str(wrapper)),
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_for(pid_file.exists, [killed], what="pip starting")
        killed.kill()  # SIGKILL: no cleanup runs, the orphaned pip keeps going
        killed.wait(timeout=60)

        rc, output = finish(start(["-q", "-p", "no:cacheprovider", trivial_test_file(tmp_path)], env))
    finally:
        kill_fake_pip(pid_file)

    assert rc == 0 and "1 passed" in output, output
    assert os.path.realpath(cache) != str(cache)
