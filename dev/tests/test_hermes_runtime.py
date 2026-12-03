"""Hermes runtime runners: scripts/hermes-python.sh and scripts/hermes-pytest.sh (launch basics).

Everything about the runtime is derived from `hermes --print-runtime-command`; no venv path
is hardcoded. Runtime-command parsing, the pytest cache and the test configuration are covered
under tests/runtime/.
"""
import json
import os
import shutil
import subprocess
import sys
import textwrap

import pytest
from rt_support import (HERMES_PYTEST_SH, HERMES_PYTHON_SH, PYTEST_TIMEOUT, REPO, UNREADABLE_PHRASE, clean_env,
                        fake_hermes_env, probe, run, run_ok, runtime_command_json)


def test_hermes_python_script_runs_on_runtime_interpreter_with_args(hermes_runtime, tmp_path):
    seen = probe(tmp_path, "print(json.dumps({'exe': sys.executable, 'argv': sys.argv[1:]}))",
                 "alpha", "--beta")

    assert os.path.realpath(seen["exe"]) == hermes_runtime["python"]
    assert seen["argv"] == ["alpha", "--beta"]


def test_hermes_python_module_form_runs_module_with_args(hermes_runtime, tmp_path):
    data = tmp_path / "in.json"
    data.write_text('{"b": 1, "a": 2}')

    proc = run_ok(HERMES_PYTHON_SH, "-m", "json.tool", "--sort-keys", "--compact", data)

    assert proc.stdout.strip() == '{"a":2,"b":1}'


def test_hermes_python_env_override_uses_given_interpreter(hermes_runtime, tmp_path):
    marker = tmp_path / "override-used"
    wrapper = tmp_path / "python-wrapper"
    wrapper.write_text(f'#!/bin/sh\n: > "{marker}"\nexec "{hermes_runtime["python"]}" "$@"\n')
    wrapper.chmod(0o755)

    seen = probe(tmp_path, "print(json.dumps({'ok': True}))", env=clean_env(HERMES_PYTHON=str(wrapper)))

    assert seen == {"ok": True}
    assert marker.exists()


def test_hermes_python_user_code_isolated_mode_with_bootstrap_loaded(hermes_runtime, tmp_path):
    seen = probe(tmp_path, """
        boot = sys.modules.get('hermes_bootstrap')
        print(json.dumps({'isolated': sys.flags.isolated,
                          'bootstrap': boot and os.path.realpath(boot.__file__)}))
    """)

    assert seen["isolated"] == 1
    assert seen["bootstrap"] == os.path.join(hermes_runtime["checkout"], "hermes_bootstrap.py")


def test_hermes_python_checkout_and_repo_root_on_sys_path_importable(hermes_runtime, tmp_path):
    seen = probe(tmp_path, """
        import hermes_constants
        print(json.dumps({'path': [os.path.realpath(p) for p in sys.path if p],
                          'constants': os.path.realpath(hermes_constants.__file__)}))
    """)

    assert hermes_runtime["checkout"] in seen["path"]
    assert os.path.realpath(REPO) in seen["path"]
    assert seen["constants"].startswith(hermes_runtime["checkout"] + os.sep)


def test_hermes_python_ml_dependencies_import_on_runtime(hermes_runtime, tmp_path):
    seen = probe(tmp_path, """
        import numpy, onnxruntime, tokenizers
        print(json.dumps({'numpy': numpy.__version__, 'onnxruntime': onnxruntime.__version__,
                          'tokenizers': tokenizers.__version__}))
    """)

    assert all(seen.values()), seen


@pytest.fixture(scope="module")
def owned_cache(tmp_path_factory):
    """A pytest cache these tests own (the first pytest run installs it): never the user's default one."""
    return tmp_path_factory.mktemp("owned-pytest-cache") / "cache"


def test_hermes_pytest_trivial_test_file_passes_on_runtime(hermes_runtime, tmp_path, owned_cache):
    report = tmp_path / "seen.json"
    (tmp_path / "test_trivial.py").write_text(textwrap.dedent(f"""
        import json, os, sys
        import pytest

        def test_trivial():
            with open({str(report)!r}, "w") as fh:
                json.dump({{"exe": sys.executable, "pytest": os.path.realpath(pytest.__file__)}}, fh)
            assert 1 + 1 == 2
    """))

    proc = run_ok(HERMES_PYTEST_SH, "-q", "-p", "no:cacheprovider", tmp_path / "test_trivial.py",
                  env=clean_env(HERMES_PYTEST_CACHE=str(owned_cache)), timeout=PYTEST_TIMEOUT)

    assert "1 passed" in proc.stdout
    seen = json.loads(report.read_text())
    assert os.path.realpath(seen["exe"]) == hermes_runtime["python"]
    assert seen["pytest"].startswith(os.path.realpath(owned_cache) + os.sep), seen


@pytest.mark.parametrize("script", [HERMES_PYTHON_SH, HERMES_PYTEST_SH], ids=lambda p: p.name)
def test_runner_script_shellcheck_clean(script):
    assert shutil.which("shellcheck"), "shellcheck is not installed; the runner scripts must be shellcheck clean"

    proc = subprocess.run(["shellcheck", str(script)], capture_output=True, text=True, timeout=60)

    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_conftest_hermes_checkout_on_sys_path_of_test_process(hermes_runtime):
    assert hermes_runtime["checkout"] in [os.path.realpath(p) for p in sys.path if p]


EXIT_CASES = {  # script, its args, expected exit code, what its stdout must show
    "script-sys-exit-7": (HERMES_PYTHON_SH, lambda d: [d / "exit7.py"], 7, ""),
    "pytest-failing-test-1": (HERMES_PYTEST_SH, lambda d: ["-q", "-p", "no:cacheprovider", d / "test_fail.py"], 1,
                              "1 failed"),
    "python-no-args-2": (HERMES_PYTHON_SH, lambda d: [], 2, ""),
}


@pytest.mark.parametrize("case", EXIT_CASES.values(), ids=EXIT_CASES.keys())
def test_runner_exit_code_propagates_to_caller(hermes_runtime, tmp_path, owned_cache, case):
    script, make_args, expected, shown = case
    (tmp_path / "exit7.py").write_text("import sys\nsys.exit(7)\n")
    (tmp_path / "test_fail.py").write_text("def test_fail():\n    assert 1 == 2\n")

    proc = run(script, *make_args(tmp_path), env=clean_env(HERMES_PYTEST_CACHE=str(owned_cache)),
               timeout=PYTEST_TIMEOUT)

    assert proc.returncode == expected, proc.stdout + proc.stderr
    assert shown in proc.stdout, proc.stdout + proc.stderr


def with_code(runtime_json, edit):
    argv = json.loads(runtime_json)
    argv[-1] = edit(argv[-1])
    return json.dumps(argv) + "\n"


ENTRY_CALL = "runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)"
UNREADABLE_OUTPUTS = {
    "garbage": lambda runtime_json, python: "not a runtime command\n",
    "banner-before-json": lambda runtime_json, python: "Hermes Agent v9 ready\n" + runtime_json,
    "json-without-c": lambda runtime_json, python: json.dumps([python, "-I"]) + "\n",
    "c-without-code": lambda runtime_json, python: json.dumps([python, "-I", "-c"]) + "\n",
    # the runpy entry call must be the code's terminal statement, not merely appear in its text
    "entry-call-not-last": lambda runtime_json, python: with_code(runtime_json, lambda c: c + "; print('tail')"),
    "entry-call-only-in-a-string": lambda runtime_json, python: with_code(
        runtime_json, lambda c: c.replace(ENTRY_CALL, "print('runpy.run_module(')")),
    # exactly one entry call, the Hermes one, and last: an earlier one would run the real CLI first
    "duplicate-entry-call": lambda runtime_json, python: with_code(
        runtime_json, lambda c: c.replace("import hermes_bootstrap;", f"import hermes_bootstrap; {ENTRY_CALL};")),
    "different-terminal-module": lambda runtime_json, python: with_code(
        runtime_json, lambda c: c.replace("'hermes_cli.main'", "'json.tool'")),
    "uncompilable-prelude": lambda runtime_json, python: with_code(
        runtime_json, lambda c: c.replace("import hermes_bootstrap;", "return; import hermes_bootstrap;")),
}


@pytest.mark.parametrize("make_output", UNREADABLE_OUTPUTS.values(), ids=UNREADABLE_OUTPUTS.keys())
def test_hermes_python_unreadable_runtime_output_fails_with_same_clear_line(hermes_runtime, tmp_path, make_output):
    script = tmp_path / "noop.py"
    script.write_text("print('user code ran')\n")
    output = make_output(runtime_command_json(), hermes_runtime["python"])

    plain = run(HERMES_PYTHON_SH, script, env=fake_hermes_env(tmp_path, output))
    overridden = run(HERMES_PYTHON_SH, script,
                     env=fake_hermes_env(tmp_path, output, HERMES_PYTHON=hermes_runtime["python"]))

    for proc in (plain, overridden):
        assert proc.returncode != 0, proc.stdout + proc.stderr
        assert "user code ran" not in proc.stdout
        assert "Traceback" not in proc.stderr, proc.stderr
        assert len(proc.stderr.strip().splitlines()) == 1, proc.stderr
        assert UNREADABLE_PHRASE in proc.stderr
    assert plain.stderr == overridden.stderr


def test_hermes_python_leading_whitespace_before_runtime_json_runs_on_runtime(hermes_runtime, tmp_path):
    env = fake_hermes_env(tmp_path, "\n  \t\n" + runtime_command_json())

    seen = probe(tmp_path, "print(json.dumps({'exe': sys.executable}))", env=env)

    assert os.path.realpath(seen["exe"]) == hermes_runtime["python"]
