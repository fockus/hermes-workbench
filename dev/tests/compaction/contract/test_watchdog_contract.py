"""Gated contract checkers for the keep-going progress watchdog (compaction-quality Task 1).

Run by mb-contract-gate.sh, one test per requirement (`-k req_NNN`); red with
"CONTRACT REQ-NNN violated: <module> is absent" until the product exists.
"""
import cq_checks_watchdog as checks
import cq_contract as cq

WATCHDOG = {"watchdog": "keep-going/watchdog.py"}


def test_req_019_stuck_run_stops_with_report(tmp_path):
    cq.run("REQ-019", checks.check_req_019, WATCHDOG, tmp_path)


def test_req_020_budget_checkpoint_continues(tmp_path):
    cq.run("REQ-020", checks.check_req_020, WATCHDOG, tmp_path)


def test_req_021_day_limit_stops(tmp_path):
    cq.run("REQ-021", checks.check_req_021, WATCHDOG, tmp_path)
