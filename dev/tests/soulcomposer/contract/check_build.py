"""Contract checkers REQ-001, REQ-002, REQ-014, REQ-016, REQ-020 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in sc_contract_checks_build.
"""

import sc_contract_checks_build as build
from sc_contract_harness import run_checker


def test_req_001_build_from_bricks(tmp_path, monkeypatch):
    run_checker(build.check_req_001, "REQ-001", tmp_path, monkeypatch)


def test_req_002_build_header_hash(tmp_path, monkeypatch):
    run_checker(build.check_req_002, "REQ-002", tmp_path, monkeypatch)


def test_req_014_missing_brick_skips_bot(tmp_path, monkeypatch):
    run_checker(build.check_req_014, "REQ-014", tmp_path, monkeypatch)


def test_req_016_size_warning(tmp_path, monkeypatch):
    run_checker(build.check_req_016, "REQ-016", tmp_path, monkeypatch)


def test_req_020_untrusted_folder_refused(tmp_path, monkeypatch):
    run_checker(build.check_req_020, "REQ-020", tmp_path, monkeypatch)
