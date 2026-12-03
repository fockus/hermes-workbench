"""Contract checkers REQ-001, REQ-002, REQ-019, REQ-003, REQ-004 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in kh_contract_checks_*.
"""

import kh_contract_checks_tick as tick
from kh_contract_harness import run_checker


def test_req_001_tick_without_model(tmp_path, monkeypatch):
    run_checker(tick.check_req_001, "REQ-001", tmp_path, monkeypatch)


def test_req_002_detection_rules(tmp_path, monkeypatch):
    run_checker(tick.check_req_002, "REQ-002", tmp_path, monkeypatch)


def test_req_019_claim_sweep_and_watchdog(tmp_path, monkeypatch):
    run_checker(tick.check_req_019, "REQ-019", tmp_path, monkeypatch)


def test_req_003_policy_table(tmp_path, monkeypatch):
    run_checker(tick.check_req_003, "REQ-003", tmp_path, monkeypatch)


def test_req_004_automatic_fixes(tmp_path, monkeypatch):
    run_checker(tick.check_req_004, "REQ-004", tmp_path, monkeypatch)
