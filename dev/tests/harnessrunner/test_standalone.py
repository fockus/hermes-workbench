import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import venv
from pathlib import Path

import hermes_constants
import jsonschema
import pytest
from harnessrunner.api import Runner
from harnessrunner.store import SessionStore, spec_record
from hr_steps import make_spec, wait_for


def _cli(*args):
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        path for path in sys.path if os.path.isabs(path) and os.path.isdir(path)
    )
    return subprocess.run(
        [sys.executable, "-m", "harnessrunner.standalone", *args],
        capture_output=True,
        env=env,
        text=True,
        timeout=10,
        check=False,
    )


def test_state_unknown_task_fails_without_session():
    task_id = "unknown-task"
    result = _cli(
        "state",
        "--task-id",
        task_id,
        "--request-id",
        f"state-{uuid.uuid4().hex}",
    )
    assert result.returncode == 1
    assert "unknown standalone run" in result.stderr.lower(), result.stderr
    assert SessionStore().load(task_id) is None


@pytest.mark.parametrize(
    ("harness", "session_id"),
    (
        ("codex", None),
        ("pi", "00000000-0000-4000-8000-000000000001"),
    ),
)
def test_start_unsupported_step_fails_before_record(tmp_path, harness, session_id):
    step = make_spec(tmp_path, harness=harness, session_id=session_id)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(spec_record(step)))
    result = _cli("start", "--spec", str(spec))
    assert result.returncode == 1
    assert "new pi" in result.stderr.lower(), result.stderr
    assert SessionStore().load(step.task_id) is None


def test_pi_state_unknown_task_fails_without_session():
    task_id = "unknown-task"
    with pytest.raises(ValueError, match="no live Pi"):
        Runner().pi_state(task_id, f"state-{uuid.uuid4().hex}")
    assert SessionStore().load(task_id) is None


def test_native_run_and_resume_refuse_standalone_record(tmp_path):
    step = make_spec(tmp_path)
    store = SessionStore()
    store.save(step.task_id, mode="standalone", state="failed")
    prior = store.load(step.task_id)
    runner = Runner()
    with pytest.raises(ValueError, match="standalone"):
        runner.run_step(step)
    with pytest.raises(ValueError, match="standalone"):
        runner.resume(step.task_id)
    assert store.load(step.task_id) == prior


def test_standalone_run_refuses_existing_native_record(tmp_path):
    step = make_spec(tmp_path, harness="pi")
    store = SessionStore()
    store.save(step.task_id, state="failed")
    prior = store.load(step.task_id)
    with pytest.raises(ValueError, match="already recorded"):
        Runner().run_step(step, standalone=True)
    assert store.load(step.task_id) == prior


@pytest.mark.skipif(
    sys.platform not in ("darwin", "linux"), reason="unsupported standalone platform"
)
def test_isolated_venv_start_keeps_its_installed_hermes_runtime(tmp_path):
    environment = tmp_path / "environment"
    venv.create(environment, symlinks=True)
    python = environment / "bin" / "python"
    site = Path(
        subprocess.check_output(
            [
                python,
                "-IB",
                "-c",
                "import sysconfig; print(sysconfig.get_path('purelib'))",
            ],
            text=True,
            timeout=10,
        ).strip()
    )

    host_constants = Path(hermes_constants.__file__).resolve()
    dependency_dirs = {
        host_constants.parent,
        Path(jsonschema.__file__).resolve().parent.parent,
        *(Path(entry) for entry in sys.path if Path(entry).name == "site-packages"),
    }
    (site / "test-dependencies.pth").write_text(
        "\n".join(map(str, sorted(dependency_dirs)))
    )
    shutil.copyfile(host_constants, site / host_constants.name)
    (site / "hermes_bootstrap.py").write_text(
        'raise RuntimeError("managed runtime entered")\n'
    )
    (tmp_path / "harnessrunner.py").write_text(
        'raise RuntimeError("untrusted cwd imported")\n'
    )
    repository = Path(__file__).resolve().parents[2]
    package = tmp_path / "installed" / "harnessrunner"
    shutil.copytree(
        repository / "harnessrunner",
        package,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    package_init = package / "__init__.py"
    with package_init.open("a") as installed:
        installed.write(
            "\nimport os as _test_os, sys as _test_sys\n"
            "if _test_sys.argv[1:2] == ['_owner']:\n"
            "    (Path(_test_os.environ['HERMES_HOME']) / 'loaded-package').write_text(__file__)\n"
        )
    step = make_spec(tmp_path, harness="pi")
    spec = tmp_path / "isolated-spec.json"
    spec.write_text(json.dumps(spec_record(step)))
    code = (
        "import runpy, sys; "
        "assert 'hermes_bootstrap' not in sys.modules; "
        "sys.path.insert(0, sys.argv.pop(1)); "
        "runpy.run_module('harnessrunner.standalone', run_name='__main__', alter_sys=True)"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    disabled_pi = bin_dir / "pi"
    disabled_pi.write_text("#!/bin/sh\nexit 1\n")
    disabled_pi.chmod(0o700)
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        result = subprocess.run(
            [
                python,
                "-IB",
                "-c",
                code,
                str(package.parent),
                "start",
                "--spec",
                str(spec),
            ],
            cwd=tmp_path,
            env={
                "HOME": home,
                "HERMES_HOME": home,
                "PATH": os.pathsep.join((str(bin_dir), os.defpath)),
                "PYTHONPATH": str(tmp_path),
            },
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        owner = json.loads(result.stdout)["owner_pid"]
        harness = Path(home) / "harness"
        ledger = harness / "ledger.jsonl"
        assert wait_for(
            lambda: ledger.is_file() and ledger.stat().st_size > 0, timeout=8
        ), "isolated owner never reached Runner"
        assert (
            Path((Path(home) / "loaded-package").read_text()).resolve() == package_init
        )
        [record] = (harness / "standalone").glob("*/run.json")
        assert json.loads(record.read_text())["owner_pid"] == owner
        [run] = map(json.loads, ledger.read_text().splitlines())
        assert run["task_id"] == step.task_id
        endpoint = record.with_name("s")
        assert wait_for(lambda: not endpoint.exists(), timeout=3)
