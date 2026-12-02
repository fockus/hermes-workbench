"""Contract checkers REQ-005, REQ-006, REQ-007, REQ-008 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in rc_contract_checks_*.
"""

import rc_contract_checks_plugin as plugin
from rc_contract_harness import run_checker


def test_req_005_recall_search_tool(tmp_path, monkeypatch):
    run_checker(plugin.check_req_005, "REQ-005", tmp_path, monkeypatch)


def test_req_006_session_start_recall(tmp_path, monkeypatch):
    run_checker(plugin.check_req_006, "REQ-006", tmp_path, monkeypatch)


def test_req_007_topic_shift_recall(tmp_path, monkeypatch):
    run_checker(plugin.check_req_007, "REQ-007", tmp_path, monkeypatch)


def test_req_008_post_compaction_recall(tmp_path, monkeypatch):
    run_checker(plugin.check_req_008, "REQ-008", tmp_path, monkeypatch)
