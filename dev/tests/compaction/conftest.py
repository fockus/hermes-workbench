"""Every compaction test runs on a private, empty ``HERMES_HOME`` set in-process before it starts, so
nothing it loads (plugins, config, spill, keep-going state) can reach the real ~/.hermes. A test that
needs a config writes its own home over this one (``private_home`` / ``hermes_home``). The frozen
contract checks under ``contract/`` keep their own setup (they may read, never write, the real config;
the session guard in ``tests/conftest.py`` blocks any write)."""
from pathlib import Path

import pytest
from cq_eval_world import state_db  # noqa: F401 -- the gate tests' state.db fixture

CONTRACT = Path(__file__).resolve().parent / "contract"


@pytest.fixture(autouse=True)
def _private_hermes_home(request, monkeypatch, tmp_path_factory):
    if CONTRACT in Path(str(request.node.path)).resolve().parents:
        return None
    home = tmp_path_factory.mktemp("hermes-home")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home
