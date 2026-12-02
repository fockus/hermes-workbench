"""Gated contract checkers for the summary template, error tails, tail and shrink (compaction-quality Task 1).

Run by mb-contract-gate.sh, one test per requirement (`-k req_NNN`); red with
"CONTRACT REQ-NNN violated: <module> is absent" until the product exists.
"""
import cq_checks_summary as checks
import cq_contract as cq

ENGINE = {"plugin": "compaction.plugin", "engine": "compaction.plugin.engine"}
ENGINE_SPILL = dict(ENGINE, spill="compaction.plugin.spill")
ENGINE_SHRINK = dict(ENGINE, shrink="compaction.plugin.shrink")
SHRINK = {"shrink": "compaction.plugin.shrink"}


def test_req_007_current_work_next_step(tmp_path):
    cq.run("REQ-007", checks.check_req_007, ENGINE, tmp_path)


def test_req_011_failed_tool_error_tails(tmp_path):
    cq.run("REQ-011", checks.check_req_011, ENGINE_SPILL, tmp_path)


def test_req_013_verbatim_tail_last_turn(tmp_path):
    cq.run("REQ-013", checks.check_req_013, ENGINE, tmp_path)


def test_req_014_never_drop_set(tmp_path):
    cq.run("REQ-014", checks.check_req_014, ENGINE_SHRINK, tmp_path)


def test_req_015_priority_shrink_order(tmp_path):
    cq.run("REQ-015", checks.check_req_015, SHRINK, tmp_path)
