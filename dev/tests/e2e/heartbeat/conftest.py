"""kanban-heartbeat e2e: HOME inside tmp_path with HERMES_HOME (also the kanban home) at ``$HOME/.hermes``, the
frozen clock of the unit suite, and a clean stock plugin-manager slate around every test."""

import dataclasses
import sys

import pytest
from kh_contract_harness import make_env


@pytest.fixture
def hb_env(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    env = dataclasses.replace(env, hermes_home=env.home / ".hermes")
    env.hermes_home.mkdir(mode=0o755)
    monkeypatch.setenv("HERMES_HOME", str(env.hermes_home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(env.hermes_home))
    return env


@pytest.fixture(autouse=True)
def stock_plugins():
    """Every cached manager dropped before and after the test, and the plugin modules it loaded."""
    import hermes_cli.plugins as host_plugins

    before = {m for m in sys.modules if m.startswith("hermes_plugins.")}
    host_plugins._reset_plugin_managers_for_tests()
    yield
    host_plugins._reset_plugin_managers_for_tests()
    for name in [m for m in sys.modules if m.startswith("hermes_plugins.") and m not in before]:
        del sys.modules[name]
