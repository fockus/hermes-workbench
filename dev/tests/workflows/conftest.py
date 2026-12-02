"""workflow-engine tests, run through ``scripts/hermes-pytest.sh``.

The Hermes checkout reaches sys.path through that runner's prelude and ``tests/conftest.py`` (which appends
the checkout named by ``hermes --print-runtime-command``); this file adds no second copy of that lookup. When
``hermes_cli`` is still not importable, the Hermes-bound files in ``HERMES_BOUND`` are not collected. The
engine tests need only Node and stay collected.

Every test gets HOME and HERMES_HOME inside its tmp_path, set in-process. The folder is ``wf-home`` so the
contract bench's own ``tmp_path/home`` and ``tmp_path/hermes`` (tests/workflows/contract) never collide.
"""

import importlib.util
from pathlib import Path

import pytest

HERMES_BOUND = ("test_seams.py",)

collect_ignore = [] if importlib.util.find_spec("hermes_cli") else list(HERMES_BOUND)


@pytest.fixture(autouse=True)
def wf_home(tmp_path, monkeypatch) -> Path:
    """The temporary HERMES_HOME (``$HOME/.hermes``) of the test."""
    home = tmp_path / "wf-home"
    hermes = home / ".hermes"
    hermes.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    return hermes
