"""Contract checkers REQ-001, REQ-002, REQ-003, REQ-026, REQ-032, REQ-036 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_runner as runner
from wf_contract_harness import run_checker


def test_req_001_claude_code_scripts_unchanged(tmp_path, monkeypatch):
    run_checker(runner.check_req_001, "REQ-001", tmp_path, monkeypatch)


def test_req_002_vendored_runtime_sandbox(tmp_path, monkeypatch):
    run_checker(runner.check_req_002, "REQ-002", tmp_path, monkeypatch)


def test_req_003_static_prescan_refusal(tmp_path, monkeypatch):
    run_checker(runner.check_req_003, "REQ-003", tmp_path, monkeypatch)


def test_req_026_agent_options(tmp_path, monkeypatch):
    run_checker(runner.check_req_026, "REQ-026", tmp_path, monkeypatch)


def test_req_032_runner_process_per_run(tmp_path, monkeypatch):
    run_checker(runner.check_req_032, "REQ-032", tmp_path, monkeypatch)


def test_req_036_engine_api(tmp_path, monkeypatch):
    run_checker(runner.check_req_036, "REQ-036", tmp_path, monkeypatch)
