"""Contract checkers REQ-008, REQ-009, REQ-010, REQ-011 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sa_contract_checks_*.
"""

import sa_contract_checks_agents as agents
from sa_contract_harness import run_checker


def test_req_008_definition_sources_precedence(tmp_path, monkeypatch):
    run_checker(agents.check_req_008, "REQ-008", tmp_path, monkeypatch)


def test_req_009_untrusted_folder_skipped(tmp_path, monkeypatch):
    run_checker(agents.check_req_009, "REQ-009", tmp_path, monkeypatch)


def test_req_010_unknown_type_refused(tmp_path, monkeypatch):
    run_checker(agents.check_req_010, "REQ-010", tmp_path, monkeypatch)


def test_req_011_body_injected_unknown_fields_warned(tmp_path, monkeypatch):
    run_checker(agents.check_req_011, "REQ-011", tmp_path, monkeypatch)
