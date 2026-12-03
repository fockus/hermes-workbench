"""Contract checkers REQ-031, REQ-035 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_ops
import cm_probe_ops
from cm_contract_support import report


def test_req_031_api_available_and_run_limits(tmp_path, monkeypatch):
    report(cm_checks_ops.check_req_031(cm_probe_ops.observe_req_031(tmp_path, monkeypatch)))


def test_req_035_child_agents_get_codemode(tmp_path, monkeypatch):
    report(cm_checks_ops.check_req_035(cm_probe_ops.observe_req_035(tmp_path, monkeypatch)))
