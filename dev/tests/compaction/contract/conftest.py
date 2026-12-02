"""The frozen contract checks run on a private HERMES_HOME set in-process, never on the real ~/.hermes: its
config used to give REQ-005 its flash retry route, and its live plugin set got loaded on the first hook
Hermes fired (track TI). The private config routes only that model (the auxiliary task the user's config
serves it by); a check that needs another home sets one over it (``cq_contract.hermes_home``)."""
import pytest

FLASH_ROUTE = "auxiliary:\n  goal_judge:\n    provider: opencode-go\n    model: deepseek-v4.1-flash\n"


@pytest.fixture(autouse=True)
def _contract_hermes_home(monkeypatch, tmp_path_factory):
    home = tmp_path_factory.mktemp("contract-hermes-home")
    (home / "config.yaml").write_text(FLASH_ROUTE)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home
