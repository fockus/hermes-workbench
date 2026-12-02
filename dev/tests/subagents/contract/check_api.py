"""Contract checkers REQ-031, REQ-032 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_team as team
from sa_contract_harness import run_checker


def test_req_031_shared_api_and_limiter(tmp_path, monkeypatch):
    run_checker(team.check_req_031, "REQ-031", tmp_path, monkeypatch)


def test_req_032_harness_agents(tmp_path, monkeypatch):
    run_checker(team.check_req_032, "REQ-032", tmp_path, monkeypatch)
