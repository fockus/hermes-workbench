"""Fixtures of the kanban-heartbeat unit tests: a temporary HOME/HERMES_HOME (also the kanban home) with a
frozen clock, and a loader of the real plugin into a recording context (both from the frozen contract harness)."""

import pytest
from kh_contract_harness import make_env, product_loader


@pytest.fixture
def hb_env(tmp_path, monkeypatch):
    return make_env(tmp_path, monkeypatch)


@pytest.fixture
def load_plugin(hb_env):
    """``load_plugin(settings=None)`` -> Surface with ``cli(*argv)`` and ``tick()``."""
    return product_loader(hb_env, "heartbeat")
