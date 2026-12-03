"""Gated contract checkers for the evaluation and release gate (compaction-quality Task 1).

Run by mb-contract-gate.sh, one test per requirement (`-k req_NNN`); red with
"CONTRACT REQ-NNN violated: <module> is absent" until the product exists.
"""
import cq_checks_eval as checks
import cq_contract as cq

EVAL = {"probes": "compaction.eval.probes", "run": "compaction.eval.run"}


def test_req_017_probe_categories_scored(tmp_path):
    cq.run("REQ-017", checks.check_req_017, EVAL, tmp_path)


def test_req_018_gate_blocks_regression(tmp_path):
    cq.run("REQ-018", checks.check_req_018, EVAL, tmp_path)
