"""Each engine checker ACCEPTS a conforming engine and REJECTS one that breaks its requirement."""
from types import SimpleNamespace

import cq_checks_engine as checks
import cq_fake_engine as fake
import pytest
from agent.context_compressor import ContextCompressor


def _stock_plugin():
    def register(ctx):
        ctx.register_context_engine(ContextCompressor(model="main-model", quiet_mode=True))

    return SimpleNamespace(plugin=SimpleNamespace(register=register),
                           engine=SimpleNamespace(QualityCompressor=fake.GoodEngine, check_config=fake.check_config))


def _accept_all(config):
    return []


@pytest.mark.parametrize("check", [checks.check_req_001, checks.check_req_002, checks.check_req_003,
                                   checks.check_req_004, checks.check_req_005, checks.check_req_006,
                                   checks.check_req_022, checks.check_req_023])
def test_engine_checker_conforming_engine_accepted(check, tmp_path):
    assert check(fake.product(), tmp_path) == []


@pytest.mark.parametrize("check, broken, expect", [
    (checks.check_req_001, _stock_plugin(), "not QualityCompressor"),
    (checks.check_req_002, fake.product(checks_stock=False), "engine registered although stock"),
    (checks.check_req_003, fake.product(check=_accept_all), "check_config accepts"),
    (checks.check_req_004, fake.product(check=_accept_all), "auxiliary.compression.model"),
    (checks.check_req_005, fake.product(fake.BareEngine), "expected exactly one retry"),
    (checks.check_req_006, fake.product(fake.BareEngine), "## File Index"),
    (checks.check_req_022, fake.product(fake.LockedDefaultClone), "clone_for_agent failed"),
    (checks.check_req_023, fake.product(fake.BareEngine), "instead of skipping"),
])
def test_engine_checker_violating_engine_rejected(check, broken, expect, tmp_path):
    assert any(expect in v for v in check(broken, tmp_path))


def test_req_003_checker_uncapped_threshold_rejected(tmp_path):
    violations = checks.check_req_003(fake.product(cap=None), tmp_path)
    assert any("threshold_tokens" in v for v in violations)
