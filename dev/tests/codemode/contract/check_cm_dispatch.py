"""Contract checkers REQ-011, REQ-012, REQ-013 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_runtime
import cm_probe_dispatch
from cm_contract_support import report


def test_req_011_gather_cap_and_parallel_safety(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_011(cm_probe_dispatch.observe_req_011(tmp_path, monkeypatch)))


def test_req_012_nested_calls_through_handle_function_call(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_012(cm_probe_dispatch.observe_req_012(tmp_path, monkeypatch)))


def test_req_013_approval_wait_excluded_denial_error(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_013(cm_probe_dispatch.observe_req_013(tmp_path, monkeypatch)))
