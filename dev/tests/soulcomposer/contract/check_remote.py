"""Contract checkers REQ-017, REQ-018, REQ-019 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sc_contract_checks_remote.
"""

import sc_contract_checks_remote as remote
from sc_contract_harness import run_checker


def test_req_017_pull_rebuild(tmp_path, monkeypatch):
    run_checker(remote.check_req_017, "REQ-017", tmp_path, monkeypatch)


def test_req_018_push_atomic(tmp_path, monkeypatch):
    run_checker(remote.check_req_018, "REQ-018", tmp_path, monkeypatch)


def test_req_019_host_local_build(tmp_path, monkeypatch):
    run_checker(remote.check_req_019, "REQ-019", tmp_path, monkeypatch)
