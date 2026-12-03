"""Contract checkers REQ-014, REQ-015, REQ-016, REQ-008 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in kh_contract_checks_*.
"""

import kh_contract_checks_owners as owners
from kh_contract_harness import run_checker


def test_req_014_owner_contract(tmp_path, monkeypatch):
    run_checker(owners.check_req_014, "REQ-014", tmp_path, monkeypatch)


def test_req_015_silent_owner_human_only(tmp_path, monkeypatch):
    run_checker(owners.check_req_015, "REQ-015", tmp_path, monkeypatch)


def test_req_016_ultracode_signal(tmp_path, monkeypatch):
    run_checker(owners.check_req_016, "REQ-016", tmp_path, monkeypatch)


def test_req_008_supervisor_bounded(tmp_path, monkeypatch):
    run_checker(owners.check_req_008, "REQ-008", tmp_path, monkeypatch)
