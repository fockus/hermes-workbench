"""The eval runs only on a cheap model (AGR-059, AGR-104): ``--model luna|haiku|sonnet|terra|deepseek-flash``
replaces the configured pair through stock's own resolution, anything else is refused before any model call,
unknown cost is not applicable on a subscription route, and the call bound is printed before the
first attempt. Hermes runtime; resolvers and agents are fakes, nothing reaches a model."""

import argparse
from types import SimpleNamespace

import pytest

from codemode.eval import cli, gate, live, route_choice

CLAUDE = route_choice.CLAUDE_SUBSCRIPTION
CODEX = "https://chatgpt.com/backend-api/codex"
OPENCODE_GO = "https://opencode.ai/zen/go/v1"
ROUTE = {"model": "m-1", "base_url": "http://127.0.0.1:9/v1", "api_key": "sk-secret-1", "api_mode": "chat_completions",
         "acp_command": None, "acp_args": None}


def parsed(*argv):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    return parser.parse_args(list(argv))


@pytest.fixture
def stock(hermes, monkeypatch):
    """Fake stock resolvers: config, runtime provider and the /model alias lookup; records requests."""
    import hermes_cli.config as config
    import hermes_cli.model_switch as model_switch
    import hermes_cli.runtime_provider as runtime_provider

    seen = {}
    monkeypatch.setattr(config, "load_config", lambda *a, **k: {"model": {"default": "gpt-6.2-astra",
                                                                          "provider": "openai-codex"}})

    def resolve(**kw):
        seen.update(kw)
        if kw["requested"] == CLAUDE:  # the external-process shape stock gives DirectSDK
            return {"provider": CLAUDE, "base_url": "process://" + CLAUDE, "api_key": CLAUDE,
                    "api_mode": "chat_completions", "command": "/usr/local/bin/claude", "args": []}
        return {"provider": kw["requested"], "base_url": "https://chatgpt.com/backend-api/codex", "api_key": "k",
                "api_mode": "codex_responses"}

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)
    monkeypatch.setattr(model_switch, "resolve_alias",
                        lambda raw, provider, *a, **k: (provider, "claude-%s-5-5[1m]" % raw, raw)
                        if raw in ("haiku", "sonnet") else None)
    return seen


def test_model_luna_resolves_to_openai_codex_gpt_6_luna(stock):
    route = route_choice.resolve("luna", live.configured_route)

    assert stock["requested"] == "openai-codex" and stock["target_model"] == "gpt-6-luna"
    assert (route["provider"], route["model"]) == ("openai-codex", "gpt-6-luna")


def test_model_haiku_resolves_to_the_claude_subscription_haiku_route_it_can_measure(stock):
    route = route_choice.resolve("haiku", live.configured_route)

    assert stock["requested"] == CLAUDE and stock["target_model"] == "claude-haiku-5-5[1m]"
    assert (route["provider"], route["model"]) == (CLAUDE, "claude-haiku-5-5[1m]")
    assert live.route_problem(route) is None  # DirectSDK gives the model Hermes's tools


def test_model_sonnet_resolves_to_the_claude_subscription_sonnet_route_it_can_measure(stock):
    route = route_choice.resolve("sonnet", live.configured_route)

    assert stock["requested"] == CLAUDE and stock["target_model"] == "claude-sonnet-5-5[1m]"
    assert (route["provider"], route["model"]) == (CLAUDE, "claude-sonnet-5-5[1m]")
    assert live.route_problem(route) is None


def test_model_terra_resolves_to_openai_codex_gpt_5_6_terra(stock):
    route = route_choice.resolve("terra", live.configured_route)

    assert stock["requested"] == "openai-codex" and stock["target_model"] == "gpt-5.6-terra"
    assert (route["provider"], route["model"]) == ("openai-codex", "gpt-5.6-terra")


def test_model_deepseek_flash_resolves_to_opencode_go_deepseek_v4_1_flash():
    seen = {}

    def configured(**kw):
        seen.update(kw)
        return {**ROUTE, **kw, "base_url": OPENCODE_GO}

    route = route_choice.resolve("deepseek-flash", configured)

    assert seen == {"provider": "opencode-go", "model": "deepseek-v4.1-flash"}
    assert (route["provider"], route["model"]) == ("opencode-go", "deepseek-v4.1-flash")


def test_model_deepseek_flash_refuses_an_overridden_opencode_endpoint():
    with pytest.raises(RuntimeError, match="endpoint"):
        route_choice.resolve("deepseek-flash", lambda **kw: {**ROUTE, **kw, "base_url": "https://proxy.example/v1"})


@pytest.mark.parametrize("name", ["luna", "haiku", "sonnet", "terra", "deepseek-flash"])
def test_a_route_that_lands_on_another_provider_is_refused_for_every_choice(stock, name):
    with pytest.raises(RuntimeError, match="openrouter"):
        route_choice.resolve(name, lambda **kw: {**ROUTE, "provider": "openrouter"})


def test_model_sonnet_refuses_a_route_on_another_model_of_the_provider(stock):
    route = {**ROUTE, "provider": CLAUDE, "model": "claude-haiku-5-5", "base_url": "process://" + CLAUDE}

    with pytest.raises(RuntimeError, match="claude-haiku-5-5"):
        route_choice.resolve("sonnet", lambda **kw: route)


def test_the_opencode_go_route_keeps_its_per_token_cost_the_others_are_subscriptions():
    assert not route_choice.is_subscription({"provider": "opencode-go"})
    for provider in ("openai-codex", CLAUDE):
        assert route_choice.is_subscription({"provider": provider})


def test_model_haiku_refuses_an_alias_that_leaves_the_subscription_provider(stock, monkeypatch):
    import hermes_cli.model_switch as model_switch

    monkeypatch.setattr(model_switch, "resolve_alias", lambda raw, provider, *a, **k: ("anthropic", "claude-haiku", raw))

    with pytest.raises(RuntimeError, match="anthropic"):
        route_choice.resolve("haiku", live.configured_route)


def test_model_haiku_refuses_an_alias_stock_cannot_resolve(stock, monkeypatch):
    import hermes_cli.model_switch as model_switch

    monkeypatch.setattr(model_switch, "resolve_alias", lambda *a, **k: None)  # the CLI would pick the model itself

    with pytest.raises(RuntimeError, match="does not resolve"):
        route_choice.resolve("haiku", live.configured_route)


def test_model_haiku_refuses_a_route_on_the_literal_alias(stock):
    route = {**ROUTE, "provider": CLAUDE, "model": "haiku", "base_url": "process://" + CLAUDE}

    with pytest.raises(RuntimeError, match="resolved to model haiku"):
        route_choice.resolve("haiku", lambda **kw: route)


def test_a_route_on_another_provider_is_refused_not_used():
    with pytest.raises(RuntimeError, match="openrouter"):
        route_choice.resolve("luna", lambda **kw: {**ROUTE, "provider": "openrouter"})


def test_an_unknown_name_is_refused_with_the_whole_list_in_the_message():
    problem = route_choice.choice_problem("astra")

    assert problem and all(name in problem for name in ("luna", "haiku", "sonnet", "terra", "deepseek-flash"))
    assert all(route_choice.choice_problem(name) is None for name in route_choice.CHOICES)


@pytest.mark.parametrize("argv", [(), ("--model", "astra"), ("--model", "gpt-6.2-astra"), ("--model", "")])
def test_a_missing_or_other_model_is_refused_before_any_model_call(monkeypatch, tmp_path, capsys, argv):
    resolved, built = [], []
    monkeypatch.setattr(live, "configured_route", lambda **kw: resolved.append(kw) or {**ROUTE, **kw})
    monkeypatch.setattr(live, "hermes_agent", lambda *a, **k: built.append(a))

    code = cli.run(parsed("--repeats", "1", *argv), root=tmp_path)

    assert code == 2 and resolved == [] and built == []
    assert "luna" in capsys.readouterr().out


def report_with(cost):
    def row(fresh, cost_value):
        return {"accepted_rate": 1.0, "fresh_input_tokens": fresh, "cached_input_tokens": 0, "cost": cost_value,
                "cost_per_accepted": cost_value}

    return {"totals": {"direct": {"fresh_input_tokens": 100, "cached_input_tokens": 0},
                       "on": {"fresh_input_tokens": 50, "cached_input_tokens": 0}},
            "classes": {"short": {"direct": row(100, cost), "on": row(50, cost)}}}


def test_unknown_cost_is_not_applicable_on_a_subscription_route():
    assert gate.rollout_gate(report_with(None), subscription=True).passed


def test_unknown_cost_is_still_refused_on_a_metered_route():
    verdict = gate.rollout_gate(report_with(None))

    assert not verdict.passed and any("unknown cost" in r for r in verdict.reasons)


def test_route_and_call_bound_are_printed_before_the_first_attempt(monkeypatch, tmp_path, capsys):
    printed_before = []
    monkeypatch.setattr(live, "configured_route", lambda **kw: {**ROUTE, **kw, "base_url": CODEX})

    def factory(mode, session_id, cwd, route=None):
        printed_before.append(capsys.readouterr().out)
        raise RuntimeError("stop here")

    monkeypatch.setattr(live, "hermes_agent", factory)

    cli.run(parsed("--model", "luna", "--repeats", "1", "--tasks", "s-read-port"), root=tmp_path,
            preflight=lambda factory, root: None)

    first = printed_before[0]
    assert "provider openai-codex, model gpt-6-luna" in first
    assert "1 tasks x 2 modes x 1 repeats x %d sends per attempt (%d iterations + summary and its retry, a hard " \
        "cap) = at most %d model requests, provider retries included" % (
            live.MAX_SENDS, live.MAX_ITERATIONS, 2 * live.MAX_SENDS) in first
    out = capsys.readouterr().out
    assert "cost: not applicable (subscription)" in out and "judged on tokens and quality" in out



@pytest.mark.parametrize("name, model", [("luna", "gpt-6.2-astra"), ("haiku", "claude-opus-5-5")])
def test_a_route_on_the_right_provider_but_another_model_is_refused(stock, name, model):
    provider = route_choice.CHOICES[name][0]

    with pytest.raises(RuntimeError, match=model):
        route_choice.resolve(name, lambda **kw: {**ROUTE, "provider": provider, "model": model})


def test_an_overridden_codex_endpoint_is_refused():
    with pytest.raises(RuntimeError, match="endpoint"):
        route_choice.resolve("luna", lambda **kw: {**ROUTE, **kw, "base_url": "https://proxy.example/codex"})


def test_a_resolved_model_mismatch_stops_the_cli_before_any_agent(monkeypatch, tmp_path):
    built = []
    monkeypatch.setattr(live, "configured_route", lambda **kw: {**ROUTE, **kw, "base_url": CODEX,
                                                               "model": "gpt-6.2-astra"})
    monkeypatch.setattr(live, "hermes_agent", lambda *a, **k: built.append(a))

    assert cli.run(parsed("--model", "luna", "--repeats", "1"), root=tmp_path) == 1 and built == []


@pytest.mark.parametrize("mode", ["direct", "on"])
def test_eval_agents_cannot_delegate_in_either_mode(hermes, monkeypatch, tmp_path, mode):
    import run_agent

    built = []
    monkeypatch.setattr(run_agent, "AIAgent", lambda **kw: built.append(kw) or SimpleNamespace(**kw))  # the agent boundary

    live.hermes_agent(mode, "codemode-eval-x", str(tmp_path), route={**ROUTE, "provider": "openai-codex"})

    assert "delegation" in built[0]["disabled_toolsets"]
    assert (live.TOOLSET in built[0]["disabled_toolsets"]) == (mode == "direct")


def test_no_accepted_short_task_fails_the_gate_on_a_subscription_route():
    report = report_with(None)
    for row in report["classes"]["short"].values():
        row.update(accepted_rate=0.0, cost_per_accepted=None)

    verdict = gate.rollout_gate(report, subscription=True)

    assert not verdict.passed and any("no accepted result" in r for r in verdict.reasons)
