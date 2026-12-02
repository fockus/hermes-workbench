"""Fixtures of the stock-order integration tests (sa_stock.py); a test module's own fixture of the same name wins."""

import pytest
from sa_phase1 import CFG, Hermes, drop_plugin_modules, write_config
from sa_stock import Main


@pytest.fixture
def boot(monkeypatch, isolated_home, tmp_path, hermes):
    """``boot()``: a fresh Hermes process with the plugin loaded (a second call is a restart)."""
    project = tmp_path / "project"
    project.mkdir()
    write_config(isolated_home, None, CFG)

    def make():
        drop_plugin_modules()
        return Hermes(monkeypatch, project)

    return make


@pytest.fixture
def store(tmp_path):
    """The session store the main agent's children write to (outside HERMES_HOME: stock guards that one)."""
    folder = tmp_path / "parent-store"
    folder.mkdir()
    return folder / "sessions.db"


@pytest.fixture
def main(store):
    return Main("main", store)
