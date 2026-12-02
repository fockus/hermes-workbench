"""Contract checkers REQ-001, REQ-002, REQ-003, REQ-004, REQ-005 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_core
import cm_probe_core
from cm_contract_support import report


def test_req_001_codemode_tool_runs_in_monty(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_001(cm_probe_core.observe_req_001(tmp_path, monkeypatch)))


def test_req_002_missing_monty_doctor_install(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_002(cm_probe_core.observe_req_002(tmp_path, monkeypatch)))


def test_req_003_no_fs_net_env_stdlib_allowlist(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_003(cm_probe_core.observe_req_003(tmp_path, monkeypatch)))


def test_req_004_forbidden_code_diagnostic_with_line(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_004(cm_probe_core.observe_req_004(tmp_path, monkeypatch)))


def test_req_005_execute_code_unchanged(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_005(cm_probe_core.observe_req_005(tmp_path, monkeypatch)))
