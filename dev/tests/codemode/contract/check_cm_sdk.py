"""Contract checkers REQ-006, REQ-007, REQ-008, REQ-009, REQ-010, REQ-033 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_core
import cm_probe_core
from cm_contract_support import report


def test_req_006_typed_stubs_minus_stop_list(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_006(cm_probe_core.observe_req_006(tmp_path, monkeypatch)))


def test_req_007_direct_tool_says_call_it_directly(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_007(cm_probe_core.observe_req_007(tmp_path, monkeypatch)))


def test_req_008_namespaces_and_parsed_json(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_008(cm_probe_core.observe_req_008(tmp_path, monkeypatch)))


def test_req_009_catalog_budget_and_search(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_009(cm_probe_core.observe_req_009(tmp_path, monkeypatch)))


def test_req_010_declared_result_schema_return(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_010(cm_probe_core.observe_req_010(tmp_path, monkeypatch)))


def test_req_033_unknown_tool_refused_before_calls(tmp_path, monkeypatch):
    report(cm_checks_core.check_req_033(cm_probe_core.observe_req_033(tmp_path, monkeypatch)))
