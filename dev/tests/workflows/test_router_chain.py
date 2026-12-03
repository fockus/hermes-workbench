"""The ``router`` alias resolves through one variant per provider, the first available winning and the rest
forming a fallback chain (AGR-100)."""

import sys
import types

import pytest
from wf_fakes import ScriptedHost

from workflows import router
from workflows.router import ROUTER_MODEL, VARIANTS, RouterHost

ALIASES = [alias for alias, _ in VARIANTS]
PROVIDERS = dict(VARIANTS)


class ByModelHost(ScriptedHost):
    """Answers a spawn by the model it carries: ``by_model[model]`` is the result."""

    def __init__(self, by_model):
        super().__init__()
        self.by_model = by_model

    def spawn(self, req):
        self.spawns.append(dict(req))
        return dict(self.by_model.get(req.get("model"), {"ok": True, "text": "label"}))


def _classifier(**kw):
    return {"agentId": "wf-run/wf-agent-1", "prompt": "pick", "label": "route", **kw}


def _only(*aliases):
    return lambda alias, provider: alias in aliases


def _models(host):
    return [req.get("model") for req in host.spawns]


def test_the_router_model_is_the_logical_alias_with_one_variant_per_provider():
    assert ROUTER_MODEL == "router"
    assert ALIASES == ["router-codex", "router-claude", "router-opencode"]
    assert list(PROVIDERS.values()) == ["openai-codex", "claude-subscription-directsdk", "opencode-go"]


def test_codex_wins_when_codex_and_claude_are_both_available():
    inner = ByModelHost({"router-codex": {"ok": True, "text": "from codex"}})

    out = RouterHost(inner, ROUTER_MODEL, available=_only("router-codex", "router-claude")).spawn(_classifier())

    assert out == {"ok": True, "text": "from codex"} and _models(inner) == ["router-codex"]


def test_an_unavailable_codex_falls_to_claude():
    inner = ByModelHost({})

    RouterHost(inner, ROUTER_MODEL, available=_only("router-claude", "router-opencode")).spawn(_classifier())

    assert _models(inner) == ["router-claude"]


def test_the_provider_of_a_variant_is_what_availability_is_asked_about():
    asked = []
    inner = ByModelHost({})

    RouterHost(inner, ROUTER_MODEL, available=lambda a, p: asked.append((a, p)) or a == "router-opencode").spawn(
        _classifier())

    assert asked == list(VARIANTS) and _models(inner) == ["router-opencode"]


def test_a_failed_codex_spawn_tries_claude_and_returns_its_answer():
    inner = ByModelHost({"router-codex": {"ok": False, "error": "codex down"},
                         "router-claude": {"ok": True, "text": "from claude"}})

    out = RouterHost(inner, ROUTER_MODEL, available=_only(*ALIASES)).spawn(_classifier())

    assert out == {"ok": True, "text": "from claude"} and _models(inner) == ["router-codex", "router-claude"]


def test_when_every_variant_fails_the_last_failure_names_the_tried_aliases():
    inner = ByModelHost({"router-codex": {"ok": False, "error": "e1"}, "router-claude": {"ok": False, "error": "e2"},
                         "router-opencode": {"ok": False, "error": "e3"}})

    out = RouterHost(inner, ROUTER_MODEL, available=_only(*ALIASES)).spawn(_classifier())

    assert out["ok"] is False and out["error"].startswith("e3")
    assert all(alias in out["error"] for alias in ALIASES)


def test_a_skipped_result_is_returned_at_once_and_not_retried():
    inner = ByModelHost({"router-codex": {"ok": False, "skipped": True, "error": "aborted"}})

    out = RouterHost(inner, ROUTER_MODEL, available=_only(*ALIASES)).spawn(_classifier())

    assert out["skipped"] is True and _models(inner) == ["router-codex"]


def test_with_no_variant_configured_the_spawn_fails_without_reaching_the_inner_host():
    inner = ByModelHost({})

    out = RouterHost(inner, ROUTER_MODEL, available=_only()).spawn(_classifier())

    assert out["ok"] is False and "router-codex" in out["error"] and inner.spawns == []


@pytest.mark.parametrize("req, expected", [
    (_classifier(model="opus"), "opus"),
    ({"agentId": "a", "prompt": "p", "label": "worker"}, None),
])
def test_an_explicit_request_model_and_other_labels_are_left_alone(req, expected):
    inner = ByModelHost({})

    RouterHost(inner, ROUTER_MODEL, available=_only(*ALIASES)).spawn(req)

    assert _models(inner) == [expected]


def test_a_pinned_model_name_behaves_as_before_without_asking_availability():
    inner = ByModelHost({"haiku": {"ok": False, "error": "no"}})

    out = RouterHost(inner, "haiku", available=lambda a, p: pytest.fail("not asked")).spawn(_classifier())

    assert out == {"ok": False, "error": "no"} and _models(inner) == ["haiku"]


def _fake_runtime(monkeypatch, config, installed):
    cfg = types.ModuleType("hermes_cli.config")
    cfg.get_config_path = lambda: "config.yaml"

    def read(path):
        if isinstance(config, Exception):
            raise config
        return config

    cfg.read_user_config_raw = read
    providers = types.ModuleType("providers")
    providers.get_provider_profile = lambda name: object() if name in installed else None
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.config", cfg)
    monkeypatch.setitem(sys.modules, "providers", providers)


def _aliases(*names):
    return {"delegation": {"backends": {"subagents": {"aliases": {n: {"provider": "p", "model": "m"} for n in names}}}}}


def test_the_default_availability_needs_a_configured_alias_and_an_installed_provider(monkeypatch):
    _fake_runtime(monkeypatch, _aliases("router-codex", "router-claude"), {"openai-codex", "opencode-go"})

    got = [router.variant_available(alias, provider) for alias, provider in VARIANTS]

    assert got == [True, False, False]  # claude is configured but not installed, opencode is not configured


@pytest.mark.parametrize("config", [RuntimeError("unreadable"), {"delegation": "oops"}, {}])
def test_an_unreadable_config_counts_every_variant_as_available_a_readable_one_without_aliases_none(
        monkeypatch, config):
    _fake_runtime(monkeypatch, config, {"openai-codex", "claude-subscription-directsdk", "opencode-go"})

    got = {router.variant_available(alias, provider) for alias, provider in VARIANTS}

    assert got == ({True} if isinstance(config, Exception) else {False})
