"""Task 5: the `subagents` DelegationProvider driven through stock Hermes (REQ-010, REQ-012).

The provider is registered in the stock delegation registry; the delegate_task schema is built by
stock `_build_dynamic_schema_overrides` from the temp HERMES_HOME's config.yaml, and routes are
resolved by stock `resolve_task_routes`. Only the credential resolver (it would reach the real
model providers) is replaced by a recorder.
"""

from types import SimpleNamespace

import pytest

SUBAGENTS = {"backend": "subagents"}


def _agent(folder, name, **front):
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", "name: %s" % name, "description: %s agent" % name]
    lines += ["%s: %s" % kv for kv in front.items()]
    (folder / ("%s.md" % name)).write_text("\n".join([*lines, "---", "BODY of %s" % name, ""]), encoding="utf-8")


@pytest.fixture
def agents(isolated_home):
    folder = isolated_home / "agents"
    _agent(folder, "opusy", model="opus", effort="high")
    _agent(folder, "mb-reviewer", model="sonnet")
    _agent(folder, "plain")
    return folder


@pytest.fixture
def provider(hermes, isolated_home, tmp_path):
    from agent.delegation_registry import _registry
    from subagents.provider import SubagentsProvider
    from subagents.registry import Registry

    project = tmp_path / "project"
    project.mkdir()
    instance = SubagentsProvider(Registry(project, hermes_home=isolated_home, home=isolated_home.parent))
    previous = _registry.snapshot_registration("subagents")
    _registry.register(instance)
    yield instance
    _registry.restore_registration("subagents", instance, previous)


@pytest.fixture
def credentials(monkeypatch):
    """Records the route each task hands to the stock credential resolver."""
    import tools.delegate_tool_routes as routes

    seen = []

    def resolve(route, parent_agent):
        seen.append(dict(route))
        return {"model": route.get("model"), "provider": route.get("provider")}

    monkeypatch.setattr(routes, "_resolve_delegation_credentials", resolve)
    return seen


def _parent():
    return SimpleNamespace(session_id="root", model="parent-model", provider="openrouter", request_overrides={})


def _route(task, config=SUBAGENTS):
    from tools.delegate_tool_routes import resolve_task_routes

    routes, error = resolve_task_routes([{"goal": "review the auth module", **task}], config, _parent())
    assert error is None
    return routes[0]


def _schema_task_properties(isolated_home, delegation):
    import yaml
    from tools.delegate_tool import _build_dynamic_schema_overrides

    (isolated_home / "config.yaml").write_text(yaml.safe_dump({"delegation": delegation}), encoding="utf-8")
    return _build_dynamic_schema_overrides()["parameters"]["properties"]["tasks"]["items"]["properties"]


def test_schema_with_subagents_backend_carries_agent_type_and_name(provider, isolated_home):
    props = _schema_task_properties(isolated_home, SUBAGENTS)

    assert {"agent_type", "name"} <= set(props)
    assert "enum" not in props["agent_type"]
    assert props == _schema_task_properties(isolated_home, SUBAGENTS)


def test_schema_without_subagents_backend_has_no_extra_parameters(provider, isolated_home):
    props = _schema_task_properties(isolated_home, {"max_spawn_depth": 5})

    assert "agent_type" not in props and "name" not in props


def test_opus_agent_type_routes_to_the_subscription_provider_with_its_effort(provider, agents, credentials):
    route = _route({"agent_type": "opusy"})

    assert route.error is None
    assert credentials[-1]["provider"] == "claude-subscription-directsdk"
    assert credentials[-1]["model"] == "opus"
    assert route.reasoning_effort == "high"


def test_task_tier_effort_overrides_the_agent_type_effort(provider, agents, credentials):
    route = _route({"agent_type": "opusy", "effort": "medium"})

    assert route.error is None and route.reasoning_effort == "medium"
    assert credentials[-1]["provider"] == "claude-subscription-directsdk"


def test_unknown_agent_type_is_refused_with_the_closest_names(provider, agents, credentials):
    route = _route({"agent_type": "mb-reviwer"})

    assert route.error and "mb-reviewer" in route.error
    assert credentials == []


@pytest.mark.parametrize("alias, provider_name, model", [
    ("gpt", "openai-codex", "gpt-6-sol"), ("kimi", "opencode-go", "kimi-k3"), ("glm", "opencode-go", "glm-5.3")])
def test_model_alias_from_the_call_overrides_the_agent_type_model(provider, agents, credentials, alias,
                                                                  provider_name, model):
    route = _route({"agent_type": "mb-reviewer", "model_alias": alias})

    assert route.error is None
    assert (credentials[-1]["provider"], credentials[-1]["model"]) == (provider_name, model)


def test_backend_settings_remap_an_alias(provider, agents, credentials):
    config = {**SUBAGENTS, "backends": {"subagents": {"aliases": {
        "opus": {"provider": "claude-subscription-directsdk-experimental", "model": "opus"}}}}}

    route = _route({"agent_type": "opusy"}, config)

    assert route.error is None
    assert credentials[-1]["provider"] == "claude-subscription-directsdk-experimental"


def test_untyped_task_keeps_the_delegation_section_route(provider, credentials):
    config = {**SUBAGENTS, "provider": "openrouter", "model": "cheap-model"}

    route = _route({}, config)

    assert route.error is None
    assert (credentials[-1]["provider"], credentials[-1]["model"]) == ("openrouter", "cheap-model")


def test_aliased_model_drops_the_delegation_section_endpoint(provider, agents, credentials):
    config = {**SUBAGENTS, "provider": "custom", "base_url": "http://local:8080/v1", "api_key": "k", "model": "m"}

    route = _route({"agent_type": "opusy"}, config)

    assert route.error is None
    assert "base_url" not in credentials[-1] and "api_key" not in credentials[-1]
    assert credentials[-1]["provider"] == "claude-subscription-directsdk"


def test_a_switched_provider_gets_none_of_the_old_endpoints_request_overrides(provider, agents, credentials):
    sentinel = {"extra_headers": {"X-Endpoint-Auth": "sentinel"}}
    config = {**SUBAGENTS, "provider": "custom", "base_url": "http://local:8080/v1", "request_overrides": sentinel}

    switched = _route({"agent_type": "opusy"}, config)
    kept = _route({"agent_type": "mb-reviewer", "model_alias": "custom-model"}, config)

    assert switched.error is None and credentials[0]["provider"] == "claude-subscription-directsdk"
    assert "request_overrides" not in credentials[0]
    assert kept.error is None and credentials[1]["request_overrides"] == sentinel  # same provider: kept


def test_harness_model_is_refused_with_the_harness_named(provider, isolated_home, credentials):
    _agent(isolated_home / "agents", "codexer", model="codex:gpt-6-sol")

    route = _route({"agent_type": "codexer"})

    assert route.error and "codex" in route.error
    assert credentials == []


def test_every_route_on_a_delegation_profile_is_refused_in_phase_1(provider, agents):
    from agent.delegation_provider import DelegationRouteError

    config = {**SUBAGENTS, "profile": "work"}

    for task in ({"goal": "g", "agent_type": "plain", "index": 0}, {"goal": "g", "index": 0}):
        with pytest.raises(DelegationRouteError, match="delegation profile 'work'"):
            provider.route_task(task, config)


def test_an_alias_to_the_configured_provider_keeps_its_endpoint_settings(provider):
    """Astra review round 2 (provider.py:111): only a provider switch drops provider-bound settings."""
    config = {**SUBAGENTS, "provider": "claude-subscription-directsdk", "base_url": "https://gw.example/v1",
              "request_overrides": {"headers": {"X-Required": "1"}}, "service_tier": "priority"}

    same = provider.route_task({"goal": "g", "model_alias": "opus"}, config)
    other = provider.route_task({"goal": "g", "model_alias": "gpt"}, config)

    assert (same["provider"], same["model"], same["base_url"], same["service_tier"]) == (
        "claude-subscription-directsdk", "opus", "https://gw.example/v1", "priority")
    assert same["request_overrides"] == {"headers": {"X-Required": "1"}}
    assert other["provider"] == "openai-codex" and not {"base_url", "request_overrides", "service_tier"} & set(other)
