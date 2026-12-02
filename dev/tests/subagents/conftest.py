"""hermes-subagents tests run on the Hermes runtime (`scripts/hermes-pytest.sh`, whose prelude and
`tests/conftest.py` put the Hermes checkout on sys.path).

Every test gets HOME and HERMES_HOME inside its tmp_path, set in-process: setting them in the
runner's environment would make the Hermes bootstrap install its dependencies there (SPIKE.md § 9).
A test whose prerequisite (the Hermes runtime) is missing fails; it never skips. The real
`~/.hermes/config.yaml` and `SOUL.md` must keep their mtimes over the whole run.
"""

import importlib
import os
from pathlib import Path

import pytest

REAL_HERMES = Path(os.path.expanduser("~")) / ".hermes"  # read before any fixture moves HOME
WATCHED = tuple(REAL_HERMES / name for name in ("config.yaml", "SOUL.md"))
HERMES_MODULES = ("tools.delegate_tool", "agent.delegation_provider", "hermes_cli.kanban_db", "hermes_cli.plugins")
KANBAN_ENV = ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK")


def _mtimes() -> dict:
    return {str(p): p.stat().st_mtime_ns for p in WATCHED if p.exists()}


@pytest.fixture(scope="session", autouse=True)
def real_hermes_untouched():
    """Fails the run when any test wrote the real ~/.hermes config or SOUL."""
    before = _mtimes()
    yield
    after = _mtimes()
    if after != before:
        pytest.fail("the test run changed the real ~/.hermes: %s -> %s" % (before, after), pytrace=False)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """HOME and HERMES_HOME under tmp_path; named so the contract harness's own dirs never collide."""
    home = tmp_path / "isolated-home"
    hermes_home = home / ".hermes"
    hermes_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    for name in KANBAN_ENV:
        monkeypatch.delenv(name, raising=False)
    return hermes_home


@pytest.fixture
def hermes():
    """The Hermes modules the plugin builds on; a missing one fails the test, never skips it."""
    loaded = {}
    for name in HERMES_MODULES:
        try:
            loaded[name] = importlib.import_module(name)
        except ImportError as exc:
            pytest.fail("Hermes runtime prerequisite %s is not importable (%r); run through "
                        "scripts/hermes-pytest.sh" % (name, exc), pytrace=False)
    return loaded


@pytest.fixture(autouse=True)
def fresh_process_per_checker(request):
    """A frozen contract checker (``contract/check_*.py``) models a fresh Hermes process, but a checker file runs its
    checks in one pytest process: the plugin's process singletons (limiter, launch ledger, store) would carry the
    children an earlier check started and never stopped into the next one. Each check imports the plugin anew; the
    modules of before come back afterwards."""
    if not request.node.path.name.startswith("check_"):
        yield
        return
    import sys

    mine = lambda name: name == "subagents" or name.startswith("subagents.")  # noqa: E731
    saved = {name: module for name, module in sys.modules.items() if mine(name)}
    for name in saved:
        del sys.modules[name]
    yield
    for name in [name for name in sys.modules if mine(name)]:
        del sys.modules[name]
    sys.modules.update(saved)
