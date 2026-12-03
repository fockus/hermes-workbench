"""Shared helpers for the Hermes runtime runner tests (scripts/hermes-python.sh, scripts/hermes-pytest.sh).

Everything about the runtime is derived from `hermes --print-runtime-command`; no venv path is
hardcoded. The scripts are driven through subprocess, so the helpers hold under any interpreter
that runs pytest (the host one or the Hermes runtime itself).
"""
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import textwrap
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
HERMES_PYTHON_SH = SCRIPTS / "hermes-python.sh"
HERMES_PYTEST_SH = SCRIPTS / "hermes-pytest.sh"
PYTEST_TIMEOUT = 600  # a cold cache makes hermes-pytest.sh install pytest first
PINNED_PYTEST = "9.2.0"
UNREADABLE_PHRASE = "cannot read the Hermes runtime command"


def clean_env(**overrides):
    env = {k: v for k, v in os.environ.items() if k not in ("HERMES_PYTHON", "HERMES_PYTEST_CACHE")}
    runner_home = env.get("_HERMES_TESTS_RUNNER_HOME")  # set by tests/conftest.py: the runner's HERMES_HOME
    if runner_home:
        env["HERMES_HOME"] = runner_home
    elif runner_home == "":
        env.pop("HERMES_HOME", None)
    env.update(overrides)
    return env


def run(script, *args, env=None, timeout=180, cwd=REPO):
    return subprocess.run(["bash", str(script), *map(str, args)], cwd=cwd, env=env or clean_env(),
                          capture_output=True, text=True, timeout=timeout)


def run_ok(script, *args, **kwargs):
    proc = run(script, *args, **kwargs)
    assert proc.returncode == 0, f"rc={proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return proc


def probe(tmp_path, body, *args, **kwargs):
    """Run a script file through hermes-python.sh; it prints one JSON line last."""
    script = tmp_path / "probe.py"
    script.write_text("import json, os, sys\n" + textwrap.dedent(body))
    proc = run_ok(HERMES_PYTHON_SH, script, *args, **kwargs)
    return json.loads(proc.stdout.strip().splitlines()[-1])


def runtime_command_json():
    return subprocess.run(["hermes", "--print-runtime-command"], capture_output=True, text=True,
                          timeout=60, check=True).stdout


def runtime_command_with(edit_code=None, python=None):
    """The live runtime command with its -c code passed through *edit_code* and/or another interpreter."""
    argv = json.loads(runtime_command_json())
    if edit_code:
        edited = edit_code(argv[-1])
        assert edited != argv[-1], "the edit did not change the runtime code"
        argv[-1] = edited
    if python:
        argv[0] = str(python)
    return json.dumps(argv) + "\n"


def fake_hermes_env(tmp_path, output, **overrides):
    """Env whose PATH starts with a `hermes` shim printing *output*; each call adds a line to hermes-calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    payload = tmp_path / "runtime-command.out"
    payload.write_text(output)
    shim = bin_dir / "hermes"
    shim.write_text(f'#!/bin/sh\necho call >> "{tmp_path / "hermes-calls"}"\ncat "{payload}"\n')
    shim.chmod(0o755)
    return clean_env(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **overrides)


def trivial_test_file(tmp_path):
    test_file = tmp_path / "test_trivial.py"
    test_file.write_text("def test_trivial():\n    assert 1 + 1 == 2\n")
    return test_file


def shell_script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    path.chmod(0o755)
    return path


def wait_for(condition, procs=(), timeout=300, what="condition"):
    """Poll *condition*; fail early with the output of any of *procs* that already exited."""
    deadline = time.monotonic() + timeout
    while not condition():
        for proc in procs:
            if proc.poll() is not None:
                out, err = proc.communicate()
                raise AssertionError(f"exited rc={proc.returncode} before {what}\n{out}\n{err}")
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def hermes_pytest_run(tmp_path, cache, *, test_file=None, env=None, script=HERMES_PYTEST_SH, **kwargs):
    """hermes-pytest.sh -q on *test_file* (default: a trivial passing test) with the test-owned *cache*."""
    env = dict(env or clean_env())
    env["HERMES_PYTEST_CACHE"] = str(cache)
    return run(script, "-q", "-p", "no:cacheprovider", test_file or trivial_test_file(tmp_path),
               env=env, timeout=PYTEST_TIMEOUT, **kwargs)


def assert_passed(proc):
    assert proc.returncode == 0 and "1 passed" in proc.stdout, f"rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}"


def assert_pinned_pytest(cache):
    install = Path(os.path.realpath(cache))
    assert (install / "pytest" / "__init__.py").is_file(), install
    assert (install / f"pytest-{PINNED_PYTEST}.dist-info").is_dir(), sorted(p.name for p in install.iterdir())
    return install


def where_test_file(tmp_path, report, extra=""):
    """A test file that records which pytest runs it (plus whatever the *extra* statements add to `seen`)."""
    test_file = tmp_path / "test_where.py"
    test_file.write_text(textwrap.dedent(f"""
        import json, os
        import pytest

        def test_where():
            seen = {{"version": pytest.__version__, "file": os.path.realpath(pytest.__file__)}}
            {extra}
            with open({str(report)!r}, "w") as fh:
                json.dump(seen, fh)
    """))
    return test_file


def published_copy(install, tmp_path, name="cache"):
    """A cache link <tmp_path>/<name> to a private copy of the ready *install* (a generation of its own)."""
    generation = tmp_path / f"{name}.copied"
    shutil.copytree(install, generation, symlinks=True)
    cache = tmp_path / name
    cache.symlink_to(generation)
    return cache, generation.resolve()


def disposable_scripts(tmp_path, edit_requirements=None):
    """A copy of scripts/ under <tmp_path>/repo (a checkout the test may damage); returns its scripts dir."""
    copy = tmp_path / "repo" / "scripts"
    shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
    if edit_requirements:
        lock = copy / "hermes-pytest-requirements.txt"
        edited = edit_requirements(lock.read_text())
        assert edited != lock.read_text(), "the edit did not change the requirements"
        lock.write_text(edited)
    return copy


def zero_hash(package):
    """Requirements edit: replace *package*'s pinned sha256 with zeros."""
    return lambda text: re.sub(rf"({package}==\S+ \\\s+--hash=sha256:)[0-9a-f]{{64}}", r"\g<1>" + "0" * 64, text)


def start(args, env, script=HERMES_PYTEST_SH, **kwargs):
    kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, **kwargs}
    return subprocess.Popen(["bash", str(script), *map(str, args)], cwd=REPO, env=env, text=True, **kwargs)


def finish(proc):
    out, err = proc.communicate(timeout=PYTEST_TIMEOUT)
    return proc.returncode, out + err


def snapshot(root):
    """{relative path: what it is} for everything under *root*, symlinks not followed."""
    tree = {}
    for top, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(top, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                tree[rel] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                tree[rel] = ("dir",)
            else:
                tree[rel] = ("file", hashlib.sha256(Path(path).read_bytes()).hexdigest())
    return tree


# Stands in for pip: logs every cancellation signal it gets; "stubborn" keeps running after one.
FAKE_PIP = """
import os, signal, sys, time
mark, pid_file, mode = sys.argv[1:4]
def stop(signum, _frame):
    with open(mark, "a") as fh:
        fh.write(f"{signum}\\n")
    if mode != "stubborn":
        sys.exit(128 + signum)
for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(sig, stop)
with open(pid_file + ".tmp", "w") as fh:
    fh.write(str(os.getpid()))
os.rename(pid_file + ".tmp", pid_file)
deadline = time.monotonic() + 600
while time.monotonic() < deadline:
    time.sleep(0.05)
"""


def slow_pip_python(tmp_path, runtime_python, mode="normal"):
    """HERMES_PYTHON wrapper whose `-m pip` hangs in FAKE_PIP; everything else runs the runtime."""
    fake_pip = tmp_path / "fake_pip.py"
    fake_pip.write_text(FAKE_PIP)
    mark, pid_file = tmp_path / "pip-signals", tmp_path / "pip.pid"
    wrapper = shell_script(tmp_path / "python-wrapper", f"""
        case " $* " in
          *" -m pip "*) exec "{runtime_python}" "{fake_pip}" "{mark}" "{pid_file}" {mode} ;;
        esac
        exec "{runtime_python}" "$@"
    """)
    return wrapper, mark, pid_file


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill_fake_pip(pid_file):
    with contextlib.suppress(ProcessLookupError, ValueError, FileNotFoundError):
        os.kill(int(pid_file.read_text()), signal.SIGKILL)
