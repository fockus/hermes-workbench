"""hermes-recall unit tests: ``recall/`` on sys.path (the RC-C convention, as the contract harness does)
and a temporary Hermes home, so the real ~/.hermes is never written."""

from pathlib import Path

import pytest

RECALL = Path(__file__).resolve().parents[2] / "recall"


@pytest.fixture(autouse=True)
def _recall_on_path(monkeypatch):
    monkeypatch.syspath_prepend(str(RECALL))


@pytest.fixture
def recall_home(tmp_path, monkeypatch):
    """A temporary Hermes root (``HERMES_HOME`` points at it for this test only)."""
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home
