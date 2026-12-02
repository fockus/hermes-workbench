"""Unit tests of the contract checks: each one ACCEPTS the conforming reference plugin and REJECTS
the reference that violates exactly its requirement; the red reason for an absent plugin is pinned."""

from __future__ import annotations

import sys
import types

import pytest
import sa_contract_checks_agents
import sa_contract_checks_core
import sa_contract_checks_runtime
import sa_contract_checks_team
from sa_contract_harness import make_env, product_loader
from sa_contract_reference import reference_loader

CHECKS = sorted(
    ((getattr(mod, name), "REQ-%s" % name.rsplit("_", 1)[1])
     for mod in (sa_contract_checks_core, sa_contract_checks_agents, sa_contract_checks_runtime,
                 sa_contract_checks_team)
     for name in dir(mod) if name.startswith("check_req_")),
    key=lambda pair: pair[1],
)
IDS = [req for _, req in CHECKS]


@pytest.fixture(autouse=True)
def own_codemode(monkeypatch):
    """The reference registers a tool filter when ``codemode`` imports; these tests use their own
    stand-in so they never depend on the code-mode plugin's build state (REQ-014's check still
    installs its own fake on top). monkeypatch restores sys.modules after each test."""
    fake = types.ModuleType("codemode")
    fake.register_tool_filter = lambda fn: None
    monkeypatch.setitem(sys.modules, "codemode", fake)


def test_checks_cover_every_gated_requirement_once():
    assert IDS == ["REQ-%03d" % n for n in range(1, 35)]


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_conforming_reference_accepted(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    check(reference_loader(env, set()), env, monkeypatch)


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_reference_violating_its_requirement_rejected(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^%s violated: " % req):
        check(reference_loader(env, {req}), env, monkeypatch)


def test_product_loader_absent_plugin_reports_declared_red(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "subagents", None)
    with pytest.raises(AssertionError, match=r"^REQ-008 violated: the subagents plugin is not loadable"):
        product_loader(env, "REQ-008")()
