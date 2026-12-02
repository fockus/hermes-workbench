"""pytest.ini and tests/conftest.py: bare `pytest` finds the repo; a broken `hermes` never aborts collection.

Each case runs a nested pytest (the pytest running these tests, without the cwd on sys.path, as the
bare `pytest` console script starts) under the same interpreter.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from rt_support import REPO, clean_env, shell_script

PYTEST_ROOT = str(Path(pytest.__file__).resolve().parents[1])
NESTED = "import sys; sys.path.insert(0, sys.argv[1]); import pytest; raise SystemExit(pytest.main(sys.argv[2:]))"


def nested_pytest(*args, cwd, env=None):
    return subprocess.run([sys.executable, "-P", "-c", NESTED, PYTEST_ROOT, "-p", "no:cacheprovider", *map(str, args)],
                          cwd=cwd, env=env or clean_env(), capture_output=True, text=True, timeout=300)


def test_bare_pytest_puts_repo_root_on_sys_path(tmp_path):
    (tmp_path / "test_root.py").write_text(
        "import os, sys\n\n"
        "def test_root():\n"
        f"    assert {os.path.realpath(REPO)!r} in [os.path.realpath(p) for p in sys.path if p]\n")

    proc = nested_pytest("-q", "-c", REPO / "pytest.ini", "--rootdir", REPO, tmp_path / "test_root.py", cwd=tmp_path)

    assert proc.returncode == 0, proc.stdout + proc.stderr


BROKEN_HERMES = {
    "garbage-output": "echo 'not json'\n",
    "empty-json-list": "echo '[]'\n",
    "json-object": "echo '{\"python\": 1}'\n",
    "invalid-utf8-stdout": "printf '\\377\\376[\"x\"]\\n'\n",
    "invalid-utf8-stderr": "printf 'broken \\377\\n' >&2\nexit 1\n",
}


@pytest.mark.parametrize("body", [*BROKEN_HERMES.values(), None], ids=[*BROKEN_HERMES, "exec-error"])
def test_conftest_broken_hermes_collects_and_fails_only_hermes_tests(tmp_path, body):
    hermes = tmp_path / "bin" / "hermes"
    if body is None:  # executable, but its interpreter does not exist: running it raises OSError
        hermes.parent.mkdir()
        hermes.write_text("#!/nonexistent/interpreter\n")
        hermes.chmod(0o755)
    else:
        shell_script(hermes, body)
    env = clean_env(PATH=f"{hermes.parent}{os.pathsep}{os.environ['PATH']}")
    target = "tests/test_hermes_runtime.py"

    collected = nested_pytest("--collect-only", "-q", target, cwd=REPO, env=env)
    needs_hermes = nested_pytest("-q", f"{target}::test_conftest_hermes_checkout_on_sys_path_of_test_process",
                                 cwd=REPO, env=env)
    unrelated = nested_pytest("-q", f"{target}::test_runner_script_shellcheck_clean", cwd=REPO, env=env)

    assert collected.returncode == 0, collected.stdout + collected.stderr
    assert needs_hermes.returncode == 1, needs_hermes.stdout + needs_hermes.stderr
    assert "ERROR at setup of test_conftest_hermes_checkout_on_sys_path_of_test_process" in needs_hermes.stdout
    assert "no Hermes runtime" in needs_hermes.stdout, needs_hermes.stdout
    assert unrelated.returncode == 0 and "2 passed" in unrelated.stdout, unrelated.stdout + unrelated.stderr
