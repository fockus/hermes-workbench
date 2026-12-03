"""Each sections checker ACCEPTS conforming sections and REJECTS ones that break its requirement."""
from types import SimpleNamespace

import cq_checks_sections as checks
import cq_fake_sections as fake
import pytest
from agent.context_compressor import ContextCompressor
from cq_fake_spill import make_spill


def _product(**overrides):
    p = fake.product(**overrides)
    p.spill = make_spill().spill
    return p


@pytest.mark.parametrize("check", [checks.check_req_008, checks.check_req_010, checks.check_req_012,
                                   checks.check_req_016])
def test_sections_checker_conforming_sections_accepted(check, tmp_path):
    assert check(_product(), tmp_path) == []


@pytest.mark.parametrize("check, broken, expect", [
    (checks.check_req_008, _product(build_file_index=fake.file_index_missing_delete), "src/a5.py ops"),
    (checks.check_req_010, _product(build_tool_journal=fake.tool_journal_untrimmed), "args_brief is 50"),
    (checks.check_req_012, _product(render_user_messages=fake.user_messages_unbounded), "kept whole past"),
    (checks.check_req_016, _product(render_user_messages=fake.user_messages_unfiltered), "synthetic row"),
])
def test_sections_checker_violating_sections_rejected(check, broken, expect, tmp_path):
    assert any(expect in v for v in check(broken, tmp_path))


def test_req_016_checker_stock_task_snapshot_rejected(tmp_path):
    product = _product()
    product.engine = SimpleNamespace(QualityCompressor=ContextCompressor)
    violations = checks.check_req_016(product, tmp_path)
    assert any("task snapshot is not the real user task" in v for v in violations)
