"""Contract checkers REQ-013, REQ-014, REQ-015, REQ-035, REQ-037 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_store as store
from wf_contract_harness import run_checker


def test_req_013_durable_run_store(tmp_path, monkeypatch):
    run_checker(store.check_req_013, "REQ-013", tmp_path, monkeypatch)


def test_req_014_resume_prefix_replay(tmp_path, monkeypatch):
    run_checker(store.check_req_014, "REQ-014", tmp_path, monkeypatch)


def test_req_015_auto_resume_at_start(tmp_path, monkeypatch):
    run_checker(store.check_req_015, "REQ-015", tmp_path, monkeypatch)


def test_req_035_bounded_summary(tmp_path, monkeypatch):
    run_checker(store.check_req_035, "REQ-035", tmp_path, monkeypatch)


def test_req_037_mermaid_diagram(tmp_path, monkeypatch):
    run_checker(store.check_req_037, "REQ-037", tmp_path, monkeypatch)
