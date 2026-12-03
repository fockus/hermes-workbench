"""Contract checkers REQ-020, REQ-021, REQ-022, REQ-026 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; probes in cm_probe_*, pure checks in cm_checks_*.
"""

import cm_checks_modes
import cm_probe_modes
from cm_contract_support import report


def test_req_020_prompt_section_rule(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_020(cm_probe_modes.observe_req_020(tmp_path, monkeypatch)))


def test_req_021_on_mode_default_defer(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_021(cm_probe_modes.observe_req_021(tmp_path, monkeypatch)))


def test_req_022_exposure_map_and_doctor_defer(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_022(cm_probe_modes.observe_req_022(tmp_path, monkeypatch)))


def test_req_026_description_byte_stable(tmp_path, monkeypatch):
    report(cm_checks_modes.check_req_026(cm_probe_modes.observe_req_026(tmp_path, monkeypatch)))
