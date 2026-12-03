"""Contract checkers REQ-003, REQ-004 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sc_contract_checks_build.
"""

import sc_contract_checks_build as build
from sc_contract_harness import run_checker


def test_req_003_hand_edit_kept(tmp_path, monkeypatch):
    run_checker(build.check_req_003, "REQ-003", tmp_path, monkeypatch)


def test_req_004_absorb_diff(tmp_path, monkeypatch):
    run_checker(build.check_req_004, "REQ-004", tmp_path, monkeypatch)
