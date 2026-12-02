"""Eval preflight before any paid attempt (hardening G5): a corrupt Monty installation, or a route
whose transport hides code mode from the model, stops the eval before it builds a single agent;
answer checking compares whole file names. Hermes runtime; nothing reaches a model."""

import argparse
import sys

import pytest
from test_deps import PINNED, _site


def eval_args(*argv):
    import codemode.cli as codemode_cli

    parser = argparse.ArgumentParser()
    codemode_cli.setup(parser)
    return parser.parse_args(["eval", *argv])


def test_eval_preflight_a_corrupt_installation_exits_1_before_any_agent(hermes, monkeypatch, tmp_path, capsys):
    import codemode.cli as codemode_cli
    from codemode import deps
    from codemode.eval import live

    _site(tmp_path, sys.version_info, PINNED)  # every file in place, but the worker cannot answer
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    built = []
    monkeypatch.setattr(live, "hermes_agent", lambda *a, **k: built.append(a))

    code = codemode_cli.run(lambda key, default=None: default, eval_args("--repeats", "1"))

    assert code == 1 and built == [] and "handshake" in capsys.readouterr().out


@pytest.mark.parametrize("route", [
    {"model": "gpt-x", "provider": "openai", "api_mode": "codex_app_server", "base_url": "https://api.openai.com/v1"},
    {"model": "m", "provider": "acp", "api_mode": "chat_completions", "acp_command": "claude-code-acp"},
])
def test_eval_preflight_a_transport_that_hides_codemode_starts_neither_arm(hermes, monkeypatch, tmp_path, capsys,
                                                                            route):
    from codemode.eval import cli as eval_cli
    from codemode.eval import live, route_choice

    built = []  # the preflight after resolution is under test: resolve hands the route straight through
    monkeypatch.setattr(route_choice, "resolve", lambda name, configured: {**route, "provider": "openai-codex"})
    monkeypatch.setattr(live, "hermes_agent", lambda *a, **k: built.append(a))

    code = eval_cli.run(eval_args("--model", "luna", "--repeats", "1"), root=tmp_path)

    assert code == 1 and built == [] and "not visible" in capsys.readouterr().out


@pytest.mark.parametrize("answer, accepted", [("beta.py", True), ("The file is beta.py.", True),
                                              ("beta.py.bak", False), ("beta.py.old.zip", False)])
def test_eval_answer_check_compares_the_whole_file_name(tmp_path, answer, accepted):
    from codemode.eval.tasks import by_id

    assert by_id("s-find-word").check(answer, tmp_path) is accepted


def test_eval_preflight_b_a_provider_qualified_model_gets_stocks_startup_route_and_native_id(hermes, monkeypatch):
    import hermes_cli.config as config
    import hermes_cli.runtime_provider as runtime_provider
    from codemode.eval import live

    seen = {}
    monkeypatch.setattr(config, "load_config", lambda *a, **k: {"model": {"default": "anthropic:claude-opus-4.6"}})

    def resolve(**kw):
        seen.update(kw)
        return {"provider": "anthropic", "base_url": "https://api.anthropic.com", "api_key": "stub-key",
                "api_mode": "anthropic_messages"}

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)

    route = live.configured_route()

    assert seen["requested"] == "anthropic" and seen["target_model"] == "claude-opus-4.6"
    assert {k: route[k] for k in ("provider", "base_url", "model", "api_mode")} == {
        "provider": "anthropic", "base_url": "https://api.anthropic.com", "model": "claude-opus-4-6",
        "api_mode": "anthropic_messages"}


class _Agent:
    """A fake at the model boundary: ``requests`` provider requests, ``priced`` of them with usage
    (stock writes ``session_cost_status`` once per usage-bearing request)."""

    rotate_to = None
    baseline_seen: list = []

    def __init__(self, mode, session_id, cwd, requests=2, priced=2):
        self.session_id, self.requests, self.priced = session_id, requests, priced
        self.session_api_calls = 0
        self.session_input_tokens, self.session_cache_write_tokens = 700, 300
        self.session_cache_read_tokens, self.session_estimated_cost_usd = 2000, 0.01

    def run_conversation(self, prompt):
        from codemode.eval import live

        for n in range(self.requests):  # stock's order: response noted, counted, usage added, priced
            self._last_response_reasoning_tokens = 0
            self.session_api_calls += 1
            if n < self.priced:
                self.session_input_tokens += 100
                self.session_cost_status = "estimated"
        if self.rotate_to:  # stock compaction gives the attempt a fresh session id
            self.session_id = self.rotate_to
            _Agent.baseline_seen.append(live.direct_baseline(self.session_id))
        return {"final_response": "8431", "messages": []}


def test_eval_preflight_d_a_request_without_usage_makes_the_measurement_incomplete(tmp_path):
    from codemode.eval import live, rollout_gate, run_eval

    def factory(mode, session_id, cwd):
        return _Agent(mode, session_id, cwd, requests=3, priced=2 if mode == "on" else 3)

    runner = live.make_runner(factory, tmp_path)
    on = runner({"id": "s-read-port", "class": "short"}, "on")
    report = run_eval([{"id": "s-read-port", "class": "short"}], live.make_runner(factory, tmp_path / "r"), repeats=1)
    verdict = rollout_gate(report)

    assert on["usage_missing"] == 1 and on["cost"] is None
    assert report["totals"]["on"]["usage_missing_requests"] == 1
    assert report["totals"]["direct"]["usage_missing_requests"] == 0
    assert not verdict.passed and any("without usage" in r for r in verdict.reasons)


def test_eval_preflight_f_a_direct_attempt_keeps_its_baseline_and_cleanup_across_session_rotation(
        hermes, monkeypatch, tmp_path):
    import hermes_cli.lifecycle as lifecycle
    from codemode.eval import live

    finalized = []
    monkeypatch.setattr(lifecycle, "finalize_session", lambda **kw: finalized.append(kw["session_id"]))
    monkeypatch.setattr(_Agent, "rotate_to", "20261122_101010_abcdef")
    _Agent.baseline_seen.clear()

    out = live.make_runner(_Agent, tmp_path)({"id": "s-read-port", "class": "short"}, "direct")

    assert out["accepted"] is True and "error" not in out
    assert _Agent.baseline_seen == [True]  # the rotated session still gets no code-mode prompt rule
    assert finalized[0].startswith(live.DIRECT_PREFIX) and finalized[1:] == ["20261122_101010_abcdef"]
    assert live.direct_baseline("20261122_101010_abcdef") is False  # tracking ends with the attempt
