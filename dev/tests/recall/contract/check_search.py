"""Contract checkers REQ-009, REQ-010, REQ-011, REQ-012 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in rc_contract_checks_*.
"""

import rc_contract_checks_search as search
from rc_contract_harness import run_checker


def test_req_009_default_scope(tmp_path, monkeypatch):
    run_checker(search.check_req_009, "REQ-009", tmp_path, monkeypatch)


def test_req_010_all_scopes(tmp_path, monkeypatch):
    run_checker(search.check_req_010, "REQ-010", tmp_path, monkeypatch)


def test_req_011_hybrid_ranking(tmp_path, monkeypatch):
    run_checker(search.check_req_011, "REQ-011", tmp_path, monkeypatch)


def test_req_012_optional_reranker(tmp_path, monkeypatch):
    run_checker(search.check_req_012, "REQ-012", tmp_path, monkeypatch)
