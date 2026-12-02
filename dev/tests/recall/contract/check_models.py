"""Contract checkers REQ-016, REQ-017, REQ-019, REQ-026 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in rc_contract_checks_*.
"""

import rc_contract_checks_models as models
from rc_contract_harness import run_checker


def test_req_016_model_identity(tmp_path, monkeypatch):
    run_checker(models.check_req_016, "REQ-016", tmp_path, monkeypatch)


def test_req_017_eval_harness(tmp_path, monkeypatch):
    run_checker(models.check_req_017, "REQ-017", tmp_path, monkeypatch)


def test_req_019_idle_unload(tmp_path, monkeypatch):
    run_checker(models.check_req_019, "REQ-019", tmp_path, monkeypatch)


def test_req_026_background_rebuild(tmp_path, monkeypatch):
    run_checker(models.check_req_026, "REQ-026", tmp_path, monkeypatch)
