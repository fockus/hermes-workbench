"""Each spill checker ACCEPTS a conforming spill hook and REJECTS one that breaks its requirement."""
import cq_checks_spill as checks
import pytest
from cq_fake_spill import make_spill


@pytest.mark.parametrize("check", [checks.check_req_009, checks.check_req_024, checks.check_req_025])
def test_spill_checker_conforming_hook_accepted(check, tmp_path):
    assert check(make_spill(), tmp_path) == []


@pytest.mark.parametrize("check, broken, expect", [
    (checks.check_req_009, make_spill(write=False), "names no existing file"),
    (checks.check_req_009, make_spill(preview=False), "more than a preview plus path"),
    (checks.check_req_024, make_spill(survives=False), "the hook raised"),
    (checks.check_req_024, make_spill(warn=False), "no warning"),
    (checks.check_req_025, make_spill(private=False), "not private"),
    (checks.check_req_025, make_spill(cleans=False), "15-day-old file survived"),
])
def test_spill_checker_violating_hook_rejected(check, broken, expect, tmp_path):
    assert any(expect in v for v in check(broken, tmp_path))


def test_req_009_checker_unregistered_hook_rejected(tmp_path):
    product = make_spill()
    product.plugin.register = lambda ctx: None
    assert checks.check_req_009(product, tmp_path) == ["compaction.plugin registers no transform_tool_result hook"]
