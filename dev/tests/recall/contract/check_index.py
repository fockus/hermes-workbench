"""Contract checkers REQ-001, REQ-002, REQ-003, REQ-004 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in rc_contract_checks_*.
"""

import rc_contract_checks_index as index
from rc_contract_harness import run_checker


def test_req_001_index_sources_with_provenance(tmp_path, monkeypatch):
    run_checker(index.check_req_001, "REQ-001", tmp_path, monkeypatch)


def test_req_002_session_summary(tmp_path, monkeypatch):
    run_checker(index.check_req_002, "REQ-002", tmp_path, monkeypatch)


def test_req_003_compaction_summary(tmp_path, monkeypatch):
    run_checker(index.check_req_003, "REQ-003", tmp_path, monkeypatch)


def test_req_004_attachment_ingest(tmp_path, monkeypatch):
    run_checker(index.check_req_004, "REQ-004", tmp_path, monkeypatch)
