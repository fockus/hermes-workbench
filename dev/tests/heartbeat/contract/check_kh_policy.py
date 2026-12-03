"""Contract checkers REQ-005, REQ-006, REQ-007, REQ-013, REQ-018 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in kh_contract_checks_*.
"""

import kh_contract_checks_policy as policy
from kh_contract_harness import run_checker


def test_req_005_approval_actions(tmp_path, monkeypatch):
    run_checker(policy.check_req_005, "REQ-005", tmp_path, monkeypatch)


def test_req_006_never_done_never_unblock(tmp_path, monkeypatch):
    run_checker(policy.check_req_006, "REQ-006", tmp_path, monkeypatch)


def test_req_007_three_actions_limit(tmp_path, monkeypatch):
    run_checker(policy.check_req_007, "REQ-007", tmp_path, monkeypatch)


def test_req_013_heartbeat_comment(tmp_path, monkeypatch):
    run_checker(policy.check_req_013, "REQ-013", tmp_path, monkeypatch)


def test_req_018_drop_changed_task(tmp_path, monkeypatch):
    run_checker(policy.check_req_018, "REQ-018", tmp_path, monkeypatch)
