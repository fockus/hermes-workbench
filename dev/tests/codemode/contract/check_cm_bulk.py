"""Contract checkers REQ-027, REQ-028 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_ops
import cm_probe_ops
from cm_contract_support import report


def test_req_027_bulk_four_outcomes_and_journal(tmp_path, monkeypatch):
    report(cm_checks_ops.check_req_027(cm_probe_ops.observe_req_027(tmp_path, monkeypatch)))


def test_req_028_lost_response_reread_no_double_write(tmp_path, monkeypatch):
    report(cm_checks_ops.check_req_028(cm_probe_ops.observe_req_028(tmp_path, monkeypatch)))
