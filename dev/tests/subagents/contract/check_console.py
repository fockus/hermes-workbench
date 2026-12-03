"""Contract checkers REQ-005, REQ-006, REQ-007 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_core as core
from sa_contract_harness import run_checker


def test_req_005_soul_orchestrator_block(tmp_path, monkeypatch):
    run_checker(core.check_req_005, "REQ-005", tmp_path, monkeypatch)


def test_req_006_console_injection(tmp_path, monkeypatch):
    run_checker(core.check_req_006, "REQ-006", tmp_path, monkeypatch)


def test_req_007_stale_console_reminder(tmp_path, monkeypatch):
    run_checker(core.check_req_007, "REQ-007", tmp_path, monkeypatch)
