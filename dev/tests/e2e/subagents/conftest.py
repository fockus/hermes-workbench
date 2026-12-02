"""hermes-subagents e2e (Task 16): HOME and HERMES_HOME inside tmp_path (set in-process only), the project as cwd, a
fresh process for the plugin's singletons and a clean stock plugin-manager slate around every test."""

import sys
import types
from types import SimpleNamespace

import pytest

KANBAN_ENV = ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK")


@pytest.fixture
def sa_home(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    hermes = home / ".hermes"
    for folder in (hermes, project / ".memory-bank"):
        folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    for name in KANBAN_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(project)
    return SimpleNamespace(home=home, hermes=hermes, project=project)


@pytest.fixture(autouse=True)
def stock_plugins(monkeypatch):
    """Fresh process singletons (limiter, ledger, team state, API parts); every cached manager and every plugin module
    the test loaded dropped before and after it."""
    import hermes_cli.plugins as host_plugins

    _drop_plugin_modules()
    from subagents.limiter import PROCESS_KEY

    monkeypatch.setitem(sys.modules, PROCESS_KEY, types.ModuleType(PROCESS_KEY))
    before = {m for m in sys.modules if m.startswith("hermes_plugins.")}
    host_plugins._reset_plugin_managers_for_tests()
    yield
    host_plugins._reset_plugin_managers_for_tests()
    for name in [m for m in sys.modules if m.startswith("hermes_plugins.") and m not in before]:
        del sys.modules[name]
    _drop_plugin_modules()


def _drop_plugin_modules():
    """The repo's own ``subagents`` modules the test imports (API, team, limiter) are built anew per test, like the
    loaded ``hermes_plugins.subagents`` copy; the process holder of their shared state is the fixture's."""
    for name in [m for m in sys.modules if (m == "subagents" or m.startswith("subagents.")) and m != "subagents._process"]:
        del sys.modules[name]
