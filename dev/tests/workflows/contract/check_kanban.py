"""Contract checkers REQ-024 - run one at a time by mb-contract-gate.sh (``-k test_<id>``).

Named check_*.py so a directory run never collects them; the checks live in wf_checks_*.
"""

import wf_checks_store as store
from wf_contract_harness import run_checker


def test_req_024_kanban_board(tmp_path, monkeypatch):
    run_checker(store.check_req_024, "REQ-024", tmp_path, monkeypatch)
