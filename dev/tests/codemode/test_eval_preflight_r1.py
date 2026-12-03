"""Eval preflight, D3 Astra round 1: every model call an attempt makes is accounted for or the
measurement is incomplete, the route is the one stock startup picks, ACP and empty endpoints are
refused, the repeat count is bounded, every rotated session is finalized and the final route is
printed before any attempt. Hermes runtime; agents are fakes at the model boundary, nothing reaches
a model."""

import argparse

import pytest

from codemode.eval import cli, live, route_choice

TASK = {"id": "s-read-port", "class": "short"}
GOOD_ROUTE = {"model": "m-1", "provider": "openrouter", "base_url": "http://127.0.0.1:9/v1", "api_key": "sk-secret-1",
              "api_mode": "chat_completions", "acp_command": None, "acp_args": None}


@pytest.fixture(autouse=True)
def no_real_agent(monkeypatch):
    """No test here may build a real agent: the production factory fails the run instead."""

    def refuse(*a, **k):
        raise AssertionError("a real Hermes agent was about to be built")

    monkeypatch.setattr(live, "hermes_agent", refuse)


class Agent:
    """Stock's order per request: the response is noted (``_last_response_reasoning_tokens``), then
    ``session_api_calls`` counts it and its usage lands in the counters before the price write.
    ``script`` lists the attempt's events: "request", "zero" (usage with no tokens), "truncated" (a
    response stock continues without counting), "rotate:<id>", or a callable."""

    script: list = ["request"]

    def __init__(self, mode, session_id, cwd):
        self.session_id = session_id
        self.session_api_calls = 0
        self.session_input_tokens = self.session_cache_write_tokens = self.session_cache_read_tokens = 0
        self.session_estimated_cost_usd = 0.0
        self.session_cost_status = "unknown"

    def run_conversation(self, prompt):
        for step in self.script:
            if callable(step):
                step()
            elif step.startswith("rotate:"):
                self.session_id = step.split(":", 1)[1]
            else:
                self._last_response_reasoning_tokens = 0
                if step != "truncated":
                    self.session_api_calls += 1
                    self.session_input_tokens += 0 if step == "zero" else 500
                    self.session_estimated_cost_usd += 0.01
                    self.session_cost_status = "estimated"
        return {"final_response": "8431", "messages": []}


def run_one(monkeypatch, tmp_path, script, mode="on"):
    monkeypatch.setattr(Agent, "script", script)
    return live.make_runner(Agent, tmp_path)(TASK, mode)


def test_a_complete_attempt_is_measured(monkeypatch, tmp_path):
    out = run_one(monkeypatch, tmp_path, ["request", "request"])

    assert "usage_missing" not in out and out["cost"] == pytest.approx(0.02)


def test_a_truncated_response_stock_continues_makes_the_measurement_incomplete(monkeypatch, tmp_path):
    out = run_one(monkeypatch, tmp_path, ["truncated", "request"])

    assert out["usage_missing"] >= 1 and out["cost"] is None


def test_a_priced_response_with_zero_input_tokens_counts_as_missing_usage(monkeypatch, tmp_path):
    out = run_one(monkeypatch, tmp_path, ["request", "zero"])

    assert out["usage_missing"] == 1 and out["cost"] is None


def test_a_delegation_makes_the_attempt_incomplete(hermes, monkeypatch, tmp_path):
    import tools.delegate_tool as delegation

    monkeypatch.setattr(delegation, "delegate_task", lambda **kw: "{}")  # the child agent is not built
    out = run_one(monkeypatch, tmp_path, ["request", lambda: delegation.delegate_task(goal="scan"), "request"])

    assert out["usage_missing"] >= 1 and out["cost"] is None
    assert delegation.delegate_task(goal="x") == "{}"  # the stub is back in place after the attempt


def test_an_auxiliary_model_call_makes_the_attempt_incomplete(hermes, monkeypatch, tmp_path):
    from types import SimpleNamespace

    import agent.aux_accounting as aux

    out = run_one(monkeypatch, tmp_path,
                  ["request", lambda: aux.record_aux_usage(SimpleNamespace(usage=None), "compression")])

    assert out["usage_missing"] >= 1 and out["cost"] is None


def test_every_session_an_attempt_rotates_through_is_finalized_once(hermes, monkeypatch, tmp_path):
    import hermes_cli.lifecycle as lifecycle

    finalized = []
    monkeypatch.setattr(lifecycle, "finalize_session", lambda **kw: finalized.append(kw["session_id"]))

    run_one(monkeypatch, tmp_path, ["request", "rotate:middle-1", "request", "rotate:last-1", "rotate:middle-1"])

    assert finalized[0].startswith("codemode-eval-on-") and finalized[1:] == ["middle-1", "last-1"]


def test_the_environment_provider_keeps_an_aggregator_slug_on_the_aggregator(hermes, monkeypatch):
    import hermes_cli.config as config
    import hermes_cli.models as models
    import hermes_cli.runtime_provider as runtime_provider

    seen = {}
    monkeypatch.setenv("HERMES_INFERENCE_PROVIDER", "openrouter")
    monkeypatch.setattr(config, "load_config", lambda *a, **k: {
        "model": {"default": "anthropic/claude-opus-4.6"},
        "providers": {"anthropic": {"api_key": "x", "base_url": "https://api.anthropic.com"}}})
    monkeypatch.setattr(models, "_find_openrouter_slug", lambda raw: raw)  # the catalog knows the slug, offline
    import agent.models_dev as models_dev

    def offline(*a, **k):
        raise RuntimeError("models.dev is not reachable in tests")

    monkeypatch.setattr(models_dev, "_fetch_models_dev_from_network", offline)  # stock falls back to its cache

    def resolve(**kw):
        seen.update(kw)
        return {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": "k",
                "api_mode": "chat_completions"}

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)

    route = live.configured_route()

    assert seen["requested"] == "openrouter" and seen["target_model"] == "anthropic/claude-opus-4.6"
    assert route["provider"] == "openrouter"


def parsed(*argv):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    return parser.parse_args(list(argv))


@pytest.mark.parametrize("change", [{"base_url": "acp+tcp://127.0.0.1:7000"}, {"base_url": "acp://agent"},
                                    {"base_url": ""}, {"base_url": None}])
def test_an_acp_or_empty_endpoint_starts_neither_arm(monkeypatch, tmp_path, capsys, change):
    built = []
    monkeypatch.setattr(route_choice, "resolve", lambda name, configured: {**GOOD_ROUTE, "provider": "openai-codex",
                                                                           **change})  # the post-resolve preflight
    monkeypatch.setattr(live, "hermes_agent", lambda *a, **k: built.append(a))

    code = cli.run(parsed("--model", "luna", "--repeats", "1"), root=tmp_path)

    assert code == 1 and built == [] and "codemode eval:" in capsys.readouterr().out


def test_a_repeat_count_above_the_protocol_is_refused_before_the_route(monkeypatch, tmp_path, capsys):
    resolved = []
    monkeypatch.setattr(live, "configured_route", lambda **kw: resolved.append(1) or GOOD_ROUTE)

    code = cli.run(parsed("--model", "luna", "--repeats", str(cli.PROTOCOL_REPEATS + 1)), root=tmp_path)

    assert code == 2 and resolved == [] and "at most %d" % cli.PROTOCOL_REPEATS in capsys.readouterr().out


def test_the_final_route_is_printed_before_the_first_attempt(monkeypatch, tmp_path, capsys):
    printed_before = []
    monkeypatch.setattr(route_choice, "resolve", lambda name, configured: {**GOOD_ROUTE, "provider": "openai-codex"})

    def factory(mode, session_id, cwd, route=None):
        printed_before.append(capsys.readouterr().out)
        raise RuntimeError("stop here")

    monkeypatch.setattr(live, "hermes_agent", factory)

    cli.run(parsed("--model", "luna", "--repeats", "1", "--tasks", "s-read-port"), root=tmp_path)

    assert "provider openai-codex, model m-1, endpoint http://127.0.0.1:9, " in printed_before[0]  # no path (round 2)
    assert "sk-secret-1" not in printed_before[0]
