"""Contract checkers REQ-023, REQ-024, REQ-028, REQ-029 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_team as team
from sa_contract_harness import run_checker


def test_req_023_team_board_lane(tmp_path, monkeypatch):
    run_checker(team.check_req_023, "REQ-023", tmp_path, monkeypatch)


def test_req_024_self_claim(tmp_path, monkeypatch):
    run_checker(team.check_req_024, "REQ-024", tmp_path, monkeypatch)


def test_req_028_file_locks_and_brief(tmp_path, monkeypatch):
    run_checker(team.check_req_028, "REQ-028", tmp_path, monkeypatch)


def test_req_029_one_team_no_nesting(tmp_path, monkeypatch):
    run_checker(team.check_req_029, "REQ-029", tmp_path, monkeypatch)
