"""Contract checkers REQ-002, REQ-003, REQ-004 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_core as core
from sa_contract_harness import run_checker


def test_req_002_balanced_mode_limits_main_agent(tmp_path, monkeypatch):
    run_checker(core.check_req_002, "REQ-002", tmp_path, monkeypatch)


def test_req_003_do_it_yourself_lifts_once(tmp_path, monkeypatch):
    run_checker(core.check_req_003, "REQ-003", tmp_path, monkeypatch)


def test_req_004_orchestrator_modes(tmp_path, monkeypatch):
    run_checker(core.check_req_004, "REQ-004", tmp_path, monkeypatch)
