"""Contract checkers REQ-025, REQ-026, REQ-027, REQ-030 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_team as team
from sa_contract_harness import run_checker


def test_req_025_failed_verification_reopens(tmp_path, monkeypatch):
    run_checker(team.check_req_025, "REQ-025", tmp_path, monkeypatch)


def test_req_026_idle_nudge_and_release(tmp_path, monkeypatch):
    run_checker(team.check_req_026, "REQ-026", tmp_path, monkeypatch)


def test_req_027_twice_failed_needs_input(tmp_path, monkeypatch):
    run_checker(team.check_req_027, "REQ-027", tmp_path, monkeypatch)


def test_req_030_team_status_commands(tmp_path, monkeypatch):
    run_checker(team.check_req_030, "REQ-030", tmp_path, monkeypatch)
