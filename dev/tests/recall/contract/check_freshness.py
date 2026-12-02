"""Contract checkers REQ-013, REQ-014, REQ-015 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in rc_contract_checks_*.
"""

import rc_contract_checks_fresh as fresh
from rc_contract_harness import run_checker


def test_req_013_turn_indexed_in_background(tmp_path, monkeypatch):
    run_checker(fresh.check_req_013, "REQ-013", tmp_path, monkeypatch)


def test_req_014_hash_reconciliation(tmp_path, monkeypatch):
    run_checker(fresh.check_req_014, "REQ-014", tmp_path, monkeypatch)


def test_req_015_catch_up_at_start(tmp_path, monkeypatch):
    run_checker(fresh.check_req_015, "REQ-015", tmp_path, monkeypatch)
