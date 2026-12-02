"""Contract checkers REQ-006, REQ-007, REQ-008, REQ-009 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sc_contract_checks_team.
"""

import sc_contract_checks_team as team
from sc_contract_harness import run_checker


def test_req_006_team_yaml_read(tmp_path, monkeypatch):
    run_checker(team.check_req_006, "REQ-006", tmp_path, monkeypatch)


def test_req_007_team_block(tmp_path, monkeypatch):
    run_checker(team.check_req_007, "REQ-007", tmp_path, monkeypatch)


def test_req_008_team_cycle_refused(tmp_path, monkeypatch):
    run_checker(team.check_req_008, "REQ-008", tmp_path, monkeypatch)


def test_req_009_description_sync(tmp_path, monkeypatch):
    run_checker(team.check_req_009, "REQ-009", tmp_path, monkeypatch)
