"""Contract checkers REQ-001, REQ-033 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_core as core
from sa_contract_harness import run_checker


def test_req_001_one_delegation_path(tmp_path, monkeypatch):
    run_checker(core.check_req_001, "REQ-001", tmp_path, monkeypatch)


def test_req_033_safe_degradation(tmp_path, monkeypatch):
    run_checker(core.check_req_033, "REQ-033", tmp_path, monkeypatch)
