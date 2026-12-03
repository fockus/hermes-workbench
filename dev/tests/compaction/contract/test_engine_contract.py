"""Gated contract checkers for the compaction engine (compaction-quality Task 1).

Run by mb-contract-gate.sh, one test per requirement (`-k req_NNN`); red with
"CONTRACT REQ-NNN violated: <module> is absent" until the product exists.
"""
import cq_checks_engine as checks
import cq_contract as cq

ENGINE = {"plugin": "compaction.plugin", "engine": "compaction.plugin.engine"}


def test_req_001_engine_extends_stock(tmp_path):
    cq.run("REQ-001", checks.check_req_001, ENGINE, tmp_path)


def test_req_002_signature_mismatch_falls_back(tmp_path):
    cq.run("REQ-002", checks.check_req_002, ENGINE, tmp_path)


def test_req_003_trigger_thresholds(tmp_path):
    cq.run("REQ-003", checks.check_req_003, ENGINE, tmp_path)


def test_req_004_summary_model_prepare_ahead(tmp_path):
    cq.run("REQ-004", checks.check_req_004, ENGINE, tmp_path)


def test_req_005_retry_on_flash(tmp_path):
    cq.run("REQ-005", checks.check_req_005, ENGINE, tmp_path)


def test_req_006_placeholder_keeps_sections(tmp_path):
    cq.run("REQ-006", checks.check_req_006, ENGINE, tmp_path)


def test_req_022_subagent_sessions_compacted(tmp_path):
    cq.run("REQ-022", checks.check_req_022, ENGINE, tmp_path)


def test_req_023_concurrent_compaction_skipped(tmp_path):
    cq.run("REQ-023", checks.check_req_023, ENGINE, tmp_path)
