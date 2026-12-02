"""soul-composer tests run on the Hermes runtime (`scripts/hermes-pytest.sh`).

Every test gets HOME and HERMES_HOME inside its tmp_path, set in-process, with a fake profiles tree: the main
profile ``~/.hermes`` (``default``) and one named profile ``coder``. No test reaches the real ~/.hermes; the
tests/conftest.py guard fails any test that writes there. The folder is ``sc-home`` so the contract harness's
own ``tmp_path/home`` never collides with it.
"""

from pathlib import Path

import pytest

PROFILES = ("coder",)


@pytest.fixture(autouse=True)
def sc_home(tmp_path, monkeypatch) -> Path:
    """The temporary main profile ``$HOME/.hermes`` (HERMES_HOME) with ``profiles/coder``."""
    home = tmp_path / "sc-home"
    hermes = home / ".hermes"
    hermes.mkdir(parents=True)
    (hermes / "config.yaml").write_text("model: fake\n", encoding="utf-8")
    for name in PROFILES:
        folder = hermes / "profiles" / name
        folder.mkdir(parents=True)
        (folder / "config.yaml").write_text("model: fake\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    return hermes
