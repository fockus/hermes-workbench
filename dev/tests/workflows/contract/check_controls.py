"""Contract checkers REQ-023, REQ-025, REQ-033, REQ-034 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_controls as controls
from wf_contract_harness import run_checker


def test_req_023_progress_card(tmp_path, monkeypatch):
    run_checker(controls.check_req_023, "REQ-023", tmp_path, monkeypatch)


def test_req_025_controls(tmp_path, monkeypatch):
    run_checker(controls.check_req_025, "REQ-025", tmp_path, monkeypatch)


def test_req_033_uc_socket(tmp_path, monkeypatch):
    run_checker(controls.check_req_033, "REQ-033", tmp_path, monkeypatch)


def test_req_034_foreign_user_refused(tmp_path, monkeypatch):
    run_checker(controls.check_req_034, "REQ-034", tmp_path, monkeypatch)
