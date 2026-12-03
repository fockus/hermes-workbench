"""Readiness of the pinned Monty installation (Astra review round 2: deps.py:54/84/129/150, cli.py:81).

Ready means the client imports in an isolated interpreter from the pinned folder and its worker
answers a script, not that the files look right. Every advertised install or repair runs the
managed installer.
The client both consumers use is the one activate() imported from the pinned folder (hardening G9).
"""

import subprocess
import sys
import types

import pytest
from cm_fakes import FakeContext
from cm_stock import run_cli
from test_deps import PINNED, _fake_pip, _site

from codemode import deps


@pytest.fixture
def core_tools(hermes, monkeypatch):
    import toolsets

    monkeypatch.setattr(toolsets, "_HERMES_CORE_TOOLS", list(toolsets._HERMES_CORE_TOOLS))


def test_a_corrupt_but_present_installation_is_not_ready_and_install_repairs_it(tmp_path, monkeypatch):
    _site(tmp_path, sys.version_info, PINNED)  # every file in place: an empty worker, a 4-byte native library
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    ran = _fake_pip(monkeypatch)

    looks = deps.status()
    deep = deps.status(deep=True)
    repaired = deps.install()

    assert looks.ok and not deep.ok and "handshake" in deep.problem
    assert len(ran) == 1 and repaired.ok and deps.status(deep=True).ok


def test_doctor_exits_non_zero_when_the_client_it_reports_on_is_refused(core_tools, tmp_path, monkeypatch):
    import codemode

    other = tmp_path / "elsewhere"
    (other / "pydantic_monty").mkdir(parents=True)
    (other / "pydantic_monty" / "__init__.py").write_text("")
    monkeypatch.delitem(sys.modules, "pydantic_monty", raising=False)
    monkeypatch.setattr(sys, "path", [str(other)] + list(sys.path))
    ctx = FakeContext()
    codemode.register(ctx)

    rc, doctor = run_cli(ctx.cli, "codemode", "doctor")

    assert "not from the pinned installation" in doctor and rc == 1


def test_both_consumers_get_the_validated_client_not_one_imported_later(monty, monkeypatch):
    from codemode import executor as ex
    from codemode import sdk

    shadow = types.ModuleType("pydantic_monty")
    shadow.__file__ = "/elsewhere/pydantic_monty/__init__.py"
    shadow.Monty = shadow.ExternalModule = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "pydantic_monty", shadow)  # a later import or path change won

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([], {}, {}))
    try:
        modules = sdk.build_sdk([], {}, {}).external_modules()
        used = runner._pm
    finally:
        runner.close()

    assert used is deps.client() is monty.pm and used is not shadow  # the client activate() validated
    assert type(modules["tools"]).__module__.startswith("pydantic_monty")


def test_deep_readiness_fails_when_the_worker_launcher_cannot_be_created(monty, monkeypatch):
    """The executor runs Monty through stopwrap's launcher in the temp folder; readiness checks that path."""
    from codemode import stopwrap

    def denied(**_kw):
        raise PermissionError(13, "Permission denied", "/tmp/codemode-x")

    assert deps.status(deep=True).ok
    monkeypatch.setattr(stopwrap.tempfile, "mkdtemp", denied)
    found = deps.status(deep=True)

    assert not found.ok and "launcher" in found.problem and "Permission denied" in found.problem


def test_deep_readiness_fails_when_the_worker_launcher_cannot_run(monty, tmp_path, monkeypatch):
    from codemode import stopwrap

    def unrunnable(_binary):
        folder = tmp_path / "launcher"
        folder.mkdir()
        (folder / "worker").write_text("#!/bin/sh\nexit 0\n")  # not executable, like a noexec temp folder
        return str(folder / "worker")

    monkeypatch.setattr(stopwrap, "launcher", unrunnable)
    found = deps.status(deep=True)

    assert not found.ok and "handshake" in found.problem


def test_deps_runs_as_a_script_the_way_doctor_advertises_it(monty):
    """``install_command`` runs this file with ``python -I``: no parent package, still a readiness answer."""
    done = subprocess.run([sys.executable, "-I", deps.__file__], capture_output=True, text=True, timeout=120,
                          check=False)

    assert "Error" not in done.stderr, done.stderr[-500:]
    assert done.returncode == 0 and done.stdout.startswith("pydantic-monty: %s in " % deps.PINNED)
