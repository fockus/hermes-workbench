"""hermes-python.sh launch inputs: hidden from the bootstrap, kept through both Hermes relaunch paths, and
never taken from an inherited HERMES_PYTHON_FIRST_PATH."""
import hashlib
import json
import os
import subprocess
import textwrap

import pytest
from rt_support import (HERMES_PYTHON_SH, REPO, SCRIPTS, assert_passed, clean_env, fake_hermes_env, published_copy,
                        hermes_pytest_run, run, runtime_command_json, runtime_command_with, where_test_file)

# Stands in for the checkout's hermes_bootstrap and logs the argv it sees. RT_RELAUNCH picks how it
# re-executes, as the real one can: "relaunch" is the dependency switch (hermes_bootstrap.py ->
# venv_sync.prepare_launch/relaunch_command, with Hermes' own relaunch_command and metadata-flag set,
# so a visible --version blocks it); "replay" is the restore after an interrupted update
# (_early_recovery.relaunch_after_restore: exec of sys.orig_argv).
FAKE_BOOTSTRAP = """
import json, os, sys
with open(os.environ["RT_BOOT_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
sys.path.append({checkout!r})
mode = os.environ.get("RT_RELAUNCH", "relaunch")
if "relaunch" in mode and not getattr(sys, "_hermes_relaunched", False):
    from hermes_cli.venv_sync import _METADATA_FLAGS, relaunch_command
    if not _METADATA_FLAGS & set(sys.argv[1:]):
        spec = getattr(sys.modules.get("__main__"), "__spec__", None)
        os.execv(sys.executable, relaunch_command(sys.executable, {root!r}, sys.argv, sys.orig_argv,
                                                  getattr(spec, "name", None)))
if "replay" in mode and not os.environ.get("RT_REPLAYED"):
    os.environ["RT_REPLAYED"] = "1"
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
"""


def fake_bootstrap_env(hermes_runtime, tmp_path, mode, **overrides):
    checkout = hermes_runtime["checkout"]
    fake_root = tmp_path / "fake-checkout"
    fake_root.mkdir()
    (fake_root / "hermes_bootstrap.py").write_text(FAKE_BOOTSTRAP.format(checkout=checkout, root=str(fake_root)))
    output = runtime_command_with(lambda code: code.replace(f"sys.path.insert(0, {checkout!r})",
                                                            f"sys.path.insert(0, {str(fake_root)!r})"))
    return fake_hermes_env(tmp_path, output, RT_BOOT_LOG=str(tmp_path / "boot.log"), RT_RELAUNCH=mode, **overrides)


def boot_views(tmp_path):
    return [json.loads(line) for line in (tmp_path / "boot.log").read_text().splitlines()]


def argv_logging_script(tmp_path):
    log = tmp_path / "user.log"
    script = tmp_path / "user.py"
    script.write_text(textwrap.dedent(f"""
        import json, sys
        with open({str(log)!r}, "a") as fh:
            fh.write(json.dumps(sys.argv[1:]) + "\\n")
    """))
    return script, log


def test_hermes_python_user_args_hidden_from_bootstrap_and_restored_after_forced_relaunch(hermes_runtime, tmp_path):
    script, user_log = argv_logging_script(tmp_path)

    proc = run(HERMES_PYTHON_SH, script, "--version", "-h", env=fake_bootstrap_env(hermes_runtime, tmp_path, "relaunch"))

    assert proc.returncode == 0, proc.stdout + proc.stderr
    views = boot_views(tmp_path)
    assert len(views) == 2, views  # the bootstrap relaunched once, then ran on
    assert not any({"--version", "-h"} & set(view) for view in views), views
    assert [json.loads(line) for line in user_log.read_text().splitlines()] == [["--version", "-h"]]


def test_hermes_python_large_unicode_argv_restored_exactly_after_forced_relaunch(hermes_runtime, tmp_path):
    args = [f"{i}:" + "é" * 1000 for i in range(200)]  # about 400 KB as UTF-8: fits one exec, not 3x of it
    script, user_log = argv_logging_script(tmp_path)

    proc = run(HERMES_PYTHON_SH, script, *args, env=fake_bootstrap_env(hermes_runtime, tmp_path, "relaunch"))

    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert len(boot_views(tmp_path)) == 2
    logged = user_log.read_text().splitlines()
    assert len(logged) == 1
    assert hashlib.sha256(logged[0].encode()).hexdigest() == hashlib.sha256(json.dumps(args).encode()).hexdigest()


RELAUNCH_BOOTS = {"relaunch": 2, "replay": 2, "relaunch+replay": 3}


@pytest.mark.parametrize("mode", RELAUNCH_BOOTS)
def test_hermes_pytest_cache_and_extra_path_survive_a_bootstrap_relaunch(hermes_runtime, tmp_path, warm_install,
                                                                         mode):
    cache, generation = published_copy(warm_install, tmp_path)
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "rt_extra_mod.py").write_text("VALUE = 'from the extra path'\n")
    report = tmp_path / "seen.json"
    test_file = where_test_file(tmp_path, report, extra="import rt_extra_mod; seen['extra'] = rt_extra_mod.VALUE")
    env = fake_bootstrap_env(hermes_runtime, tmp_path, mode, HERMES_PYTHON_EXTRA_PATH=str(extra))

    assert_passed(hermes_pytest_run(tmp_path, cache, test_file=test_file, env=env))

    assert len(boot_views(tmp_path)) == RELAUNCH_BOOTS[mode]
    seen = json.loads(report.read_text())
    assert seen["file"].startswith(str(generation) + os.sep), seen
    assert seen["extra"] == "from the extra path"


# rt_probe_mod in the inherited HERMES_PYTHON_FIRST_PATH dir would shadow the real one if it were honoured.
SHADOW = "import json; print(json.dumps({'from': 'the inherited first path'}))\n"
REAL = "import json, sys; print(json.dumps({'from': 'the extra path', 'path': sys.path}))\n"
FIRST_PATH_ENTRIES = {
    "hermes-python-script": lambda py, script: ["bash", str(HERMES_PYTHON_SH), str(script)],
    "hermes-python-module": lambda py, script: ["bash", str(HERMES_PYTHON_SH), "-m", "rt_probe_mod"],
    "runner-module": lambda py, script: [py, "-I", str(SCRIPTS / "hermes_runner.py"), runtime_command_json().strip(),
                                         str(REPO), str(script)],
}


@pytest.mark.parametrize("command", FIRST_PATH_ENTRIES.values(), ids=FIRST_PATH_ENTRIES.keys())
def test_inherited_first_path_ignored_by_public_entry_points(hermes_runtime, tmp_path, command):
    shadow, real = tmp_path / "shadow", tmp_path / "real"
    for folder, body in ((shadow, SHADOW), (real, REAL)):
        folder.mkdir()
        (folder / "rt_probe_mod.py").write_text(body)
    script = tmp_path / "probe.py"
    script.write_text("import rt_probe_mod\n")
    env = clean_env(HERMES_PYTHON_FIRST_PATH=str(shadow), HERMES_PYTHON_EXTRA_PATH=str(real))

    proc = subprocess.run(command(hermes_runtime["python"], script), cwd=REPO, env=env, capture_output=True, text=True,
                          timeout=180)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    seen = json.loads(proc.stdout.strip().splitlines()[-1])
    assert seen["from"] == "the extra path"
    assert str(shadow) not in seen["path"]
