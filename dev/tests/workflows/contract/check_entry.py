"""Contract checkers REQ-004, REQ-005, REQ-006, REQ-012, REQ-016 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_entry as entry
from wf_contract_harness import run_checker


def test_req_004_tool_opt_in_rule(tmp_path, monkeypatch):
    run_checker(entry.check_req_004, "REQ-004", tmp_path, monkeypatch)


def test_req_005_model_run_refused(tmp_path, monkeypatch):
    run_checker(entry.check_req_005, "REQ-005", tmp_path, monkeypatch)


def test_req_006_saved_workflow_commands(tmp_path, monkeypatch):
    run_checker(entry.check_req_006, "REQ-006", tmp_path, monkeypatch)


def test_req_012_unnamed_pattern_routes(tmp_path, monkeypatch):
    run_checker(entry.check_req_012, "REQ-012", tmp_path, monkeypatch)


def test_req_016_saved_workflow_lookup(tmp_path, monkeypatch):
    run_checker(entry.check_req_016, "REQ-016", tmp_path, monkeypatch)
