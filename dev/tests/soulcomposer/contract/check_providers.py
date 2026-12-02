"""Contract checkers REQ-005, REQ-015 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sc_contract_checks_team.
"""

import sc_contract_checks_team as team
from sc_contract_harness import run_checker


def test_req_005_provider_bricks_one_writer(tmp_path, monkeypatch):
    run_checker(team.check_req_005, "REQ-005", tmp_path, monkeypatch)


def test_req_015_provider_cache_fallback(tmp_path, monkeypatch):
    run_checker(team.check_req_015, "REQ-015", tmp_path, monkeypatch)
