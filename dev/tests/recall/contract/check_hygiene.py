"""Contract checkers REQ-020, REQ-021, REQ-022, REQ-023, REQ-024, REQ-025, REQ-028 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in rc_contract_checks_*.
"""

import rc_contract_checks_fresh as fresh
import rc_contract_checks_plugin as plugin
import rc_contract_checks_service as service
from rc_contract_harness import run_checker


def test_req_020_routing_table(tmp_path, monkeypatch):
    run_checker(plugin.check_req_020, "REQ-020", tmp_path, monkeypatch)


def test_req_021_fail_open(tmp_path, monkeypatch):
    run_checker(plugin.check_req_021, "REQ-021", tmp_path, monkeypatch)


def test_req_022_session_delete(tmp_path, monkeypatch):
    run_checker(fresh.check_req_022, "REQ-022", tmp_path, monkeypatch)


def test_req_023_deleted_file_pruned(tmp_path, monkeypatch):
    run_checker(fresh.check_req_023, "REQ-023", tmp_path, monkeypatch)


def test_req_024_redaction(tmp_path, monkeypatch):
    run_checker(plugin.check_req_024, "REQ-024", tmp_path, monkeypatch)


def test_req_025_binary_and_cap(tmp_path, monkeypatch):
    run_checker(service.check_req_025, "REQ-025", tmp_path, monkeypatch)


def test_req_028_untrusted_frame(tmp_path, monkeypatch):
    run_checker(plugin.check_req_028, "REQ-028", tmp_path, monkeypatch)
