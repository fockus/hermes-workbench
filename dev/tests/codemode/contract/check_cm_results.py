"""Contract checkers REQ-014, REQ-015, REQ-016, REQ-017, REQ-032 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_runtime
import cm_probe_results
from cm_contract_support import report


def test_req_014_result_logs_metrics_error_shape(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_014(cm_probe_results.observe_req_014(tmp_path, monkeypatch)))


def test_req_015_overflow_head_tail_spill(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_015(cm_probe_results.observe_req_015(tmp_path, monkeypatch)))


def test_req_016_no_raw_nested_results(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_016(cm_probe_results.observe_req_016(tmp_path, monkeypatch)))


def test_req_017_session_repl_persists_and_renews(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_017(cm_probe_results.observe_req_017(tmp_path, monkeypatch)))


def test_req_032_secrets_masked(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_032(cm_probe_results.observe_req_032(tmp_path, monkeypatch)))
