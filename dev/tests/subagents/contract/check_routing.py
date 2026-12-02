"""Contract checkers REQ-012, REQ-013, REQ-014 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_agents as agents
from sa_contract_harness import run_checker


def test_req_012_model_route_per_agent(tmp_path, monkeypatch):
    run_checker(agents.check_req_012, "REQ-012", tmp_path, monkeypatch)


def test_req_013_child_tool_enforcement(tmp_path, monkeypatch):
    run_checker(agents.check_req_013, "REQ-013", tmp_path, monkeypatch)


def test_req_014_tool_list_filter(tmp_path, monkeypatch):
    run_checker(agents.check_req_014, "REQ-014", tmp_path, monkeypatch)
