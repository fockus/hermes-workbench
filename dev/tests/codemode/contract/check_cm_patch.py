"""Contract checkers REQ-023, REQ-024, REQ-025, REQ-036 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_modes
import cm_probe_patch
from cm_contract_support import report


def test_req_023_only_mode_hides_declared_tools(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_023(cm_probe_patch.observe_req_023(tmp_path, monkeypatch)))


def test_req_024_patch_idempotent_backup_version_check(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_024(cm_probe_patch.observe_req_024(tmp_path, monkeypatch)))


def test_req_025_missing_patch_falls_back_with_warning(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_025(cm_probe_patch.observe_req_025(tmp_path, monkeypatch)))


def test_req_036_tool_filter_on_list_and_catalog(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_036(cm_probe_patch.observe_req_036(tmp_path, monkeypatch)))
