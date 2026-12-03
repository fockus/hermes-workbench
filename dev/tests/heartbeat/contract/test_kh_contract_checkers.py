"""Unit tests of the kanban-heartbeat contract checks: each one ACCEPTS the conforming reference plugin
and REJECTS the reference that violates exactly its requirement; the red reason of an absent plugin is pinned."""

from __future__ import annotations

import importlib
import sys

import kh_contract_checks_owners
import kh_contract_checks_policy
import kh_contract_checks_questions
import kh_contract_checks_tick
import pytest
from kh_contract_harness import make_env, product_loader
from kh_contract_reference import reference_loader

GATED = [1, 2, 19, 3, 4, 5, 6, 7, 13, 18, 9, 10, 11, 12, 17, 14, 15, 16, 8]
CHECKS = sorted(
    ((getattr(mod, name), "REQ-%s" % name.rsplit("_", 1)[1])
     for mod in (kh_contract_checks_tick, kh_contract_checks_policy, kh_contract_checks_questions,
                 kh_contract_checks_owners)
     for name in dir(mod) if name.startswith("check_req_")),
    key=lambda pair: pair[1],
)
IDS = [req for _, req in CHECKS]


def test_checks_cover_every_gated_requirement_once():
    assert IDS == sorted("REQ-%03d" % n for n in GATED)


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_conforming_reference_accepted(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    check(reference_loader(env, set()), env, monkeypatch)


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_reference_violating_its_requirement_rejected(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^%s violated: " % req):
        check(reference_loader(env, {req}), env, monkeypatch)


# product deviations a check must reject beyond the plain violating fixture of its requirement
DEVIATIONS = [
    (kh_contract_checks_tick.check_req_001, "REQ-001", "REQ-001:model-import"),
    (kh_contract_checks_tick.check_req_001, "REQ-001", "REQ-001:lock-retry"),
    (kh_contract_checks_tick.check_req_004, "REQ-004", "REQ-004:drop-assignee"),
    (kh_contract_checks_owners.check_req_008, "REQ-008", "REQ-008:split-counter"),
    (kh_contract_checks_owners.check_req_008, "REQ-008", "REQ-008:bad-schema"),
]
# conforming implementations a check must not reject
VARIANTS = [(kh_contract_checks_owners.check_req_015, "REQ-015:sigalrm")]


@pytest.mark.parametrize(("check", "req", "tag"), DEVIATIONS, ids=[tag for *_, tag in DEVIATIONS])
def test_check_reference_deviation_rejected(check, req, tag, tmp_path, monkeypatch):
    importlib.import_module("agent.auxiliary_client")  # as when an earlier test in the run loaded it
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^%s violated: " % req):
        check(reference_loader(env, {tag}), env, monkeypatch)


@pytest.mark.parametrize(("check", "tag"), VARIANTS, ids=[tag for _, tag in VARIANTS])
def test_check_conforming_variant_accepted(check, tag, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    check(reference_loader(env, {tag}), env, monkeypatch)


def test_product_loader_absent_plugin_reports_declared_red(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "heartbeat", None)
    with pytest.raises(AssertionError, match=r"^REQ-001 violated: the heartbeat plugin is not loadable"):
        product_loader(env, "REQ-001")()
