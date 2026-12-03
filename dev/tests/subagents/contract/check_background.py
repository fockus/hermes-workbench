"""Contract checkers REQ-018, REQ-019, REQ-034 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_runtime as runtime
from sa_contract_harness import run_checker


def test_req_018_names_rewrite(tmp_path, monkeypatch):
    run_checker(runtime.check_req_018, "REQ-018", tmp_path, monkeypatch)


def test_req_019_short_results(tmp_path, monkeypatch):
    run_checker(runtime.check_req_019, "REQ-019", tmp_path, monkeypatch)


def test_req_034_restart_recovery_console(tmp_path, monkeypatch):
    run_checker(runtime.check_req_034, "REQ-034", tmp_path, monkeypatch)
