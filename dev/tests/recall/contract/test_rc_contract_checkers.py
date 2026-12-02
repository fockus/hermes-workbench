"""Unit tests of the hermes-recall contract checks: each one ACCEPTS the conforming reference (service
and plugin) and REJECTS the reference that violates exactly its requirement; the red reason for an
absent product is pinned."""

from __future__ import annotations

import socket
import sys

import pytest
import rc_contract_harness
import rc_contract_checks_fresh
import rc_contract_checks_index
import rc_contract_checks_models
import rc_contract_checks_plugin
import rc_contract_checks_search
import rc_contract_checks_service
from rc_contract_harness import http, make_env, product_loader
from rc_contract_plugin import loaded
from rc_contract_reference import reference_loader

GATED = [*range(1, 30)]
CHECKS = sorted(
    ((getattr(mod, name), "REQ-%s" % name.rsplit("_", 1)[1])
     for mod in (rc_contract_checks_fresh, rc_contract_checks_index, rc_contract_checks_models, rc_contract_checks_plugin,
                 rc_contract_checks_search, rc_contract_checks_service)
     for name in dir(mod) if name.startswith("check_req_")),
    key=lambda pair: pair[1],
)
IDS = [req for _, req in CHECKS]


def test_checks_cover_every_gated_requirement_once():
    assert IDS == ["REQ-%03d" % n for n in GATED]


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_conforming_reference_accepted(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    check(reference_loader(env, set()), env, monkeypatch)


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_reference_violating_its_requirement_rejected(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^%s violated: " % req):
        check(reference_loader(env, {req}), env, monkeypatch)


def test_product_loader_absent_service_reports_declared_red(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "hermes_recall", None)
    with pytest.raises(AssertionError, match=r"^REQ-018 violated: hermes_recall.server is not importable"):
        product_loader(env, "REQ-018", monkeypatch).create_server(env.hermes_home, embedder=None)


def test_product_loader_absent_plugin_reports_declared_red(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "recall", None)
    with pytest.raises(AssertionError, match=r"^REQ-005 violated: the recall plugin is not loadable"):
        product_loader(env, "REQ-005", monkeypatch).plugin()


def test_product_loader_broken_product_import_propagates(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    package = tmp_path / "repo" / "recall" / "hermes_recall"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("from hermes_recall.missing_part import thing\n")
    monkeypatch.setattr(rc_contract_harness, "REPO", tmp_path / "repo")
    monkeypatch.delitem(sys.modules, "hermes_recall", raising=False)
    with pytest.raises(ModuleNotFoundError, match="hermes_recall.missing_part"):
        product_loader(env, "REQ-018", monkeypatch).create_server(env.hermes_home, embedder=None)


def test_loopback_guard_refuses_unregistered_port(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    with socket.socket() as sock, pytest.raises(OSError, match="contract checker"):
        sock.connect(("127.0.0.1", port))
    with pytest.raises(OSError, match="contract checker"):
        http("GET", "http://127.0.0.1:%d/v1/status" % port)
    env.ports.add(port)
    with socket.socket() as sock, pytest.raises(ConnectionRefusedError):
        sock.connect(("127.0.0.1", port))


def test_fake_service_answers_only_the_contract_methods(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with loaded(reference_loader(env, set()), env) as (_surface, fake):
        wrong = [http("GET", fake.url + "/v1/search")[0], http("GET", fake.url + "/v1/index/turn")[0],
                 http("POST", fake.url + "/v1/sessions/s-1", {})[0]]
        right = http("POST", fake.url + "/v1/search", {"query": "q"})[0]
    assert wrong == [405, 405, 405] and right == 200
    assert len(fake.searches()) == 1 and fake.posts("/v1/index/turn") == []
