"""Contract checkers REQ-020, REQ-021, REQ-022 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_runtime as runtime
from sa_contract_harness import run_checker


def test_req_020_send_message_delivery(tmp_path, monkeypatch):
    run_checker(runtime.check_req_020, "REQ-020", tmp_path, monkeypatch)


def test_req_021_agent_message_marked(tmp_path, monkeypatch):
    run_checker(runtime.check_req_021, "REQ-021", tmp_path, monkeypatch)


def test_req_022_agents_send_command(tmp_path, monkeypatch):
    run_checker(runtime.check_req_022, "REQ-022", tmp_path, monkeypatch)
