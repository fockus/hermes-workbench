"""Contract checkers REQ-018, REQ-029, REQ-027 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in rc_contract_checks_*.
"""

import rc_contract_checks_service as service
from rc_contract_harness import run_checker


def test_req_018_local_service(tmp_path, monkeypatch):
    run_checker(service.check_req_018, "REQ-018", tmp_path, monkeypatch)


def test_req_029_status(tmp_path, monkeypatch):
    run_checker(service.check_req_029, "REQ-029", tmp_path, monkeypatch)


def test_req_027_write_queue_wal(tmp_path, monkeypatch):
    run_checker(service.check_req_027, "REQ-027", tmp_path, monkeypatch)
