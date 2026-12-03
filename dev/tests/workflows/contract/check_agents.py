"""Contract checkers REQ-007, REQ-008, REQ-009, REQ-027, REQ-028, REQ-029, REQ-030 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_agents as agents
from wf_contract_harness import run_checker


def test_req_007_hermes_child_agents(tmp_path, monkeypatch):
    run_checker(agents.check_req_007, "REQ-007", tmp_path, monkeypatch)


def test_req_008_harness_routing(tmp_path, monkeypatch):
    run_checker(agents.check_req_008, "REQ-008", tmp_path, monkeypatch)


def test_req_009_unhonourable_agent_fails(tmp_path, monkeypatch):
    run_checker(agents.check_req_009, "REQ-009", tmp_path, monkeypatch)


def test_req_027_worktree_branch_kept(tmp_path, monkeypatch):
    run_checker(agents.check_req_027, "REQ-027", tmp_path, monkeypatch)


def test_req_028_gate_failure(tmp_path, monkeypatch):
    run_checker(agents.check_req_028, "REQ-028", tmp_path, monkeypatch)


def test_req_029_failed_agent_null(tmp_path, monkeypatch):
    run_checker(agents.check_req_029, "REQ-029", tmp_path, monkeypatch)


def test_req_030_schema_retry(tmp_path, monkeypatch):
    run_checker(agents.check_req_030, "REQ-030", tmp_path, monkeypatch)
