"""Contract checkers REQ-029, REQ-030 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_ops
import cm_probe_ops
from cm_contract_support import report


def test_req_029_eval_paired_ab_report(tmp_path, monkeypatch):
    report(cm_checks_ops.check_req_029(cm_probe_ops.observe_req_029(tmp_path, monkeypatch)))


def test_req_030_rollout_gate_thresholds(tmp_path, monkeypatch):
    report(cm_checks_ops.check_req_030(cm_probe_ops.observe_req_030(tmp_path, monkeypatch)))
