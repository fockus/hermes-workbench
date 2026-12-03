"""Each summary checker ACCEPTS a conforming product and REJECTS one that breaks its requirement."""
from types import SimpleNamespace

import cq_checks_summary as checks
import cq_fake_engine as fake
import cq_fake_shrink as shrink
import cq_fake_spill as spill
import pytest


def _product(engine_cls=fake.GoodEngine, shrink_fn=shrink.shrink_summary):
    p = fake.product(engine_cls)
    return SimpleNamespace(plugin=p.plugin, engine=p.engine, spill=spill.make_spill().spill,
                           shrink=shrink.product(shrink_fn).shrink)


@pytest.mark.parametrize("check", [checks.check_req_007, checks.check_req_011, checks.check_req_013,
                                   checks.check_req_014, checks.check_req_015])
def test_summary_checker_conforming_product_accepted(check, tmp_path):
    assert check(_product(), tmp_path) == []


@pytest.mark.parametrize("check, broken, expect", [
    (checks.check_req_007, _product(fake.BareEngine), "no ## Current Work"),
    (checks.check_req_011, _product(fake.BareEngine), "last 40 lines of the S-LINE"),
    (checks.check_req_013, _product(fake.BareEngine), "tail budget"),
    (checks.check_req_014, _product(shrink_fn=shrink.truncating), "never-drop section ## Goal lost"),
    (checks.check_req_014, _product(fake.BareEngine), "## File Index"),
    (checks.check_req_015, _product(shrink_fn=shrink.no_journal_counts), "older tool-journal entries"),
    (checks.check_req_015, _product(shrink_fn=shrink.actions_before_hypotheses), "old hypotheses stayed whole"),
])
def test_summary_checker_violating_product_rejected(check, broken, expect, tmp_path):
    assert any(expect in v for v in check(broken, tmp_path))


def test_req_015_checker_shrinking_past_the_log_rejected(tmp_path):
    def everything(text, cap_tokens=12000):
        return shrink.shrink_summary(text, -1)

    violations = checks.check_req_015(_product(shrink_fn=everything), tmp_path)
    assert any("trimming went past the session log" in v for v in violations)
