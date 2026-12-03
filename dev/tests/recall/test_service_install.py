"""hermes-recall launch agent (spec Task 6; REQ-018): recall/service/install.sh fills the plist template and
installs it. Every case runs with a temporary HOME and HERMES_HOME, a `hermes` shim (rt_support), and
`launchctl` / `uname` shims on PATH; nothing is installed for real and launchd is never called."""

import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INSTALL = REPO / "recall" / "service" / "install.sh"
LABEL = "ai.hermes.recall"


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "tests" / "runtime"))
    import rt_support

    home, hermes_home, shims = tmp_path / "home", tmp_path / "hermes", tmp_path / "shims"
    home.mkdir()
    hermes_home.mkdir()
    calls = tmp_path / "launchctl-calls"
    rt_support.shell_script(shims / "launchctl", 'echo "$*" >> "%s"\n' % calls)

    def interpreter(check):
        """The runtime interpreter, except that the service's package check answers ``check``: the real
        check would start the Hermes bootstrap, which must not run under a temporary HOME."""
        return rt_support.shell_script(tmp_path / "python-shim", """
            case "$*" in
              *"hermes_recall.server --check"*) echo "%s"; case "%s" in missing*) exit 1 ;; esac; exit 0 ;;
            esac
            exec "%s" "$@"
        """ % (check, check, sys.executable))

    def run(*args, check="ok: numpy, onnxruntime, tokenizers", uname="Darwin"):
        python = interpreter(check)
        rt_support.shell_script(shims / "uname", "echo %s\n" % uname)
        env = rt_support.fake_hermes_env(tmp_path, rt_support.runtime_command_with(python=python),
                                         HOME=str(home), HERMES_HOME=str(hermes_home))
        env["PATH"] = "%s%s%s" % (shims, os.pathsep, env["PATH"])
        return subprocess.run(["bash", str(INSTALL), *args], env=env, capture_output=True, text=True, timeout=180)

    def written():
        return sorted(str(p.relative_to(home)) for p in home.rglob("*"))

    return type("Box", (), dict(run=staticmethod(run), home=home, hermes_home=hermes_home, calls=calls,
                                written=staticmethod(written), hermes_bin=tmp_path / "bin", shim=tmp_path / "python-shim"))


def test_dry_run_prints_a_filled_plist_and_writes_nothing(box):
    proc = box.run("--dry-run", "--port", "8799")

    assert proc.returncode == 0, proc.stderr
    plist = plistlib.loads(proc.stdout.encode())
    env = plist["EnvironmentVariables"]
    assert plist["Label"] == LABEL and plist["Nice"] == 5 and plist["KeepAlive"] is True and plist["RunAtLoad"] is True
    assert plist["ProgramArguments"] == ["/bin/bash", str(REPO / "scripts" / "hermes-python.sh"), "-m",
                                         "hermes_recall.server", "--port", "8799",
                                         "--model", "pplx-v1"]
    assert env["HERMES_PYTHON_EXTRA_PATH"] == str(REPO / "recall") and env["HERMES_PYTHON"] == str(box.shim)
    assert str(box.hermes_bin) in env["PATH"].split(os.pathsep)
    logs = str(box.hermes_home / "recall" / "logs") + os.sep
    assert plist["StandardOutPath"].startswith(logs) and plist["StandardErrorPath"].startswith(logs)
    assert not re.search(r"@[A-Z_]+@", proc.stdout)
    assert box.written() == [] and not box.calls.exists()


def test_dry_run_passes_the_chosen_model_to_the_service(box):
    proc = box.run("--dry-run", "--model", "pplx-context")

    assert proc.returncode == 0, proc.stderr
    assert plistlib.loads(proc.stdout.encode())["ProgramArguments"][-2:] == ["--model", "pplx-context"]


@pytest.mark.parametrize("name", ["", "Frida", "-x", ".a", "a b", "a/b", "a;b"])
def test_bad_model_name_exits_2_and_writes_nothing(box, name):
    proc = box.run("--dry-run", "--model", name)

    assert proc.returncode == 2 and "--model" in proc.stderr
    assert box.written() == [] and not box.calls.exists()


def test_missing_runtime_package_refuses_and_writes_nothing(box):
    proc = box.run("--port", "8799", check="missing: onnxruntime")

    assert proc.returncode == 1 and "onnxruntime" in proc.stderr
    assert box.written() == [] and not box.calls.exists()


def test_non_macos_is_refused_with_the_scheduled_task_note(box):
    proc = box.run("--dry-run", uname="Linux")

    assert proc.returncode == 1
    assert "Scheduled Task" in proc.stderr and "schtasks /Create /SC ONLOGON" in proc.stderr
    assert "hermes-python.sh -m hermes_recall.server" in proc.stderr
    assert box.written() == [] and not box.calls.exists()


def test_install_writes_the_agent_and_restarts_it(box):
    proc = box.run("--port", "8799")

    agent = box.home / "Library" / "LaunchAgents" / ("%s.plist" % LABEL)
    assert proc.returncode == 0, proc.stderr
    assert plistlib.loads(agent.read_bytes())["ProgramArguments"][-3:] == ["8799", "--model", "pplx-v1"]
    assert box.calls.read_text().splitlines() == [
        "bootout gui/%d/%s" % (os.getuid(), LABEL), "bootstrap gui/%d %s" % (os.getuid(), agent)]
    assert (box.hermes_home / "recall" / "logs").is_dir()


def test_server_check_lists_a_missing_package(monkeypatch, capsys):
    from hermes_recall import server

    monkeypatch.setattr(server, "PACKAGES", ("numpy", "no_such_recall_package"))

    assert server.main(["--check"]) == 1
    assert capsys.readouterr().out.splitlines() == ["missing: no_such_recall_package"]


def test_server_without_numpy_refuses_to_start_and_says_why(tmp_path):
    code = ("import sys; sys.modules['numpy'] = None; sys.path.insert(0, %r)\n"
            "from hermes_recall.server import main\nsys.exit(main(['--port', '0']))") % str(REPO / "recall")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "HERMES_HOME": str(tmp_path)})

    assert proc.returncode == 1 and "numpy is required" in proc.stderr and "Traceback" not in proc.stderr
