"""Every compaction test runs on a private, empty ``HERMES_HOME`` set in-process before it starts, so
nothing it loads (plugins, config, spill, keep-going state) can reach the real ~/.hermes. A test that
needs a config writes its own home over this one (``private_home`` / ``hermes_home``)."""
import pytest


@pytest.fixture(autouse=True)
def _private_hermes_home(monkeypatch, tmp_path_factory):
    home = tmp_path_factory.mktemp("hermes-home")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home
