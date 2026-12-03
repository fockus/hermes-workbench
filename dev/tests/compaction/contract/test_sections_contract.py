"""Gated contract checkers for the deterministic summary sections (compaction-quality Task 1).

Run by mb-contract-gate.sh, one test per requirement (`-k req_NNN`); red with
"CONTRACT REQ-NNN violated: <module> is absent" until the product exists.
"""
import cq_checks_sections as checks
import cq_contract as cq

SECTIONS = {"sections": "compaction.plugin.sections"}
SECTIONS_SPILL = dict(SECTIONS, spill="compaction.plugin.spill")
SECTIONS_ENGINE = dict(SECTIONS, engine="compaction.plugin.engine")


def test_req_008_file_index(tmp_path):
    cq.run("REQ-008", checks.check_req_008, SECTIONS, tmp_path)


def test_req_010_tool_journal(tmp_path):
    cq.run("REQ-010", checks.check_req_010, SECTIONS_SPILL, tmp_path)


def test_req_012_user_messages_verbatim(tmp_path):
    cq.run("REQ-012", checks.check_req_012, SECTIONS, tmp_path)


def test_req_016_synthetic_rows_excluded(tmp_path):
    cq.run("REQ-016", checks.check_req_016, SECTIONS_ENGINE, tmp_path)
