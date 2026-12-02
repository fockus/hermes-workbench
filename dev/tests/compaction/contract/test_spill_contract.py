"""Gated contract checkers for the spill hook (compaction-quality Task 1).

Run by mb-contract-gate.sh, one test per requirement (`-k req_NNN`); red with
"CONTRACT REQ-NNN violated: <module> is absent" until the product exists.
"""
import cq_checks_spill as checks
import cq_contract as cq

SPILL = {"plugin": "compaction.plugin", "spill": "compaction.plugin.spill"}


def test_req_009_large_result_preview_and_path(tmp_path):
    cq.run("REQ-009", checks.check_req_009, SPILL, tmp_path)


def test_req_024_write_failure_inline_warning(tmp_path):
    cq.run("REQ-024", checks.check_req_024, SPILL, tmp_path)


def test_req_025_private_retention_cap(tmp_path):
    cq.run("REQ-025", checks.check_req_025, SPILL, tmp_path)
