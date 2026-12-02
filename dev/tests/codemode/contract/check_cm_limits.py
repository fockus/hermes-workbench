"""Contract checkers REQ-018, REQ-019, REQ-034 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_runtime
import cm_probe_dispatch
from cm_contract_support import report


def test_req_018_script_limits_and_pragma(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_018(cm_probe_dispatch.observe_req_018(tmp_path, monkeypatch)))


def test_req_019_limit_stop_with_partial_and_split(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_019(cm_probe_dispatch.observe_req_019(tmp_path, monkeypatch)))


def test_req_034_refusal_stops_the_script(tmp_path, monkeypatch):
    report(cm_checks_runtime.check_req_034(cm_probe_dispatch.observe_req_034(tmp_path, monkeypatch)))
