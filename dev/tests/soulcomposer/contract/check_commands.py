"""Contract checkers REQ-010, REQ-011, REQ-012, REQ-013 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sc_contract_checks_cli.
"""

import sc_contract_checks_cli as cli
from sc_contract_harness import run_checker


def test_req_010_session_start_build(tmp_path, monkeypatch):
    run_checker(cli.check_req_010, "REQ-010", tmp_path, monkeypatch)


def test_req_011_soul_new_clone(tmp_path, monkeypatch):
    run_checker(cli.check_req_011, "REQ-011", tmp_path, monkeypatch)


def test_req_012_doctor_report(tmp_path, monkeypatch):
    run_checker(cli.check_req_012, "REQ-012", tmp_path, monkeypatch)


def test_req_013_import_round_trip(tmp_path, monkeypatch):
    run_checker(cli.check_req_013, "REQ-013", tmp_path, monkeypatch)
