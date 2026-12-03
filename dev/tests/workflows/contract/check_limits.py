"""Contract checkers REQ-017, REQ-018, REQ-019, REQ-020, REQ-021, REQ-022, REQ-031 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_limits as limits
from wf_contract_harness import run_checker


def test_req_017_caps(tmp_path, monkeypatch):
    run_checker(limits.check_req_017, "REQ-017", tmp_path, monkeypatch)


def test_req_018_size_question(tmp_path, monkeypatch):
    run_checker(limits.check_req_018, "REQ-018", tmp_path, monkeypatch)


def test_req_019_headless_cut(tmp_path, monkeypatch):
    run_checker(limits.check_req_019, "REQ-019", tmp_path, monkeypatch)


def test_req_020_item_cap_error(tmp_path, monkeypatch):
    run_checker(limits.check_req_020, "REQ-020", tmp_path, monkeypatch)


def test_req_021_budget_total(tmp_path, monkeypatch):
    run_checker(limits.check_req_021, "REQ-021", tmp_path, monkeypatch)


def test_req_022_large_workflow_warning(tmp_path, monkeypatch):
    run_checker(limits.check_req_022, "REQ-022", tmp_path, monkeypatch)


def test_req_031_idle_stop(tmp_path, monkeypatch):
    run_checker(limits.check_req_031, "REQ-031", tmp_path, monkeypatch)
