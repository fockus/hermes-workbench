"""Contract checkers REQ-010, REQ-011 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_entry as entry
from wf_contract_harness import run_checker


def test_req_010_pattern_templates_and_skill(tmp_path, monkeypatch):
    run_checker(entry.check_req_010, "REQ-010", tmp_path, monkeypatch)


def test_req_011_route_and_evaluate_guardrails(tmp_path, monkeypatch):
    run_checker(entry.check_req_011, "REQ-011", tmp_path, monkeypatch)
