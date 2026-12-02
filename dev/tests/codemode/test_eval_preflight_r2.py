"""Eval preflight, D3 Astra round 2: the route banner never shows a credential, an iteration-limit
summary makes the attempt incomplete, MoA is refused before any agent, and the eval's agents run
without compaction. Hermes runtime; fakes at the model boundary, the network is blocked
by the codemode conftest."""

import argparse
from types import SimpleNamespace

import pytest

from codemode.eval import cli, live, route_choice

ROUTE = {"model": "m-1", "provider": "custom", "base_url": "http://127.0.0.1:9/v1", "api_key": "sk-secret-1",
         "api_mode": "chat_completions", "acp_command": None, "acp_args": None}


def parsed(*argv):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    return parser.parse_args(list(argv))


def test_the_banner_shows_only_scheme_host_and_port_of_the_endpoint():
    route = {**ROUTE, "base_url": "https://user:hunter2@gw.example:8443/v1/chat?key=sk-in-query#frag"}

    banner = live.describe(route)

    assert "endpoint https://gw.example:8443" in banner
    assert not any(part in banner for part in ("hunter2", "user", "sk-in-query", "/v1", "frag", "sk-secret-1"))


class LimitedAgent:
    """Stock's order per request; the iteration budget runs out, so stock asks for one summary."""

    def __init__(self, mode, session_id, cwd):
        self.session_id, self.session_api_calls, self.session_input_tokens = session_id, 0, 0
        self.session_cost_status = "unknown"
        self.session_estimated_cost_usd = 0.0

    def _handle_max_iterations(self, messages, api_call_count):
        self.session_input_tokens += 5000  # the summary request, outside the counted loop
        return "8431"

    def run_conversation(self, prompt):
        self._last_response_reasoning_tokens = 0
        self.session_api_calls += 1
        self.session_input_tokens += 500
        self.session_cost_status = "estimated"
        return {"final_response": self._handle_max_iterations([], 1), "messages": []}


def test_an_iteration_limit_summary_makes_the_attempt_incomplete(tmp_path):
    out = live.make_runner(LimitedAgent, tmp_path)({"id": "s-read-port", "class": "short"}, "on")

    assert out["usage_missing"] >= 1 and out["cost"] is None


@pytest.mark.parametrize("change", [{"model": "moa:default"}, {"model": "MoA:fast"}])  # the provider is --model's
def test_a_moa_route_is_refused_before_any_agent(monkeypatch, tmp_path, capsys, change):
    built = []
    monkeypatch.setattr(route_choice, "resolve", lambda name, configured: {**ROUTE, "provider": "openai-codex",
                                                                           **change})  # the post-resolve preflight
    monkeypatch.setattr(live, "hermes_agent", lambda *a, **k: built.append(a))

    code = cli.run(parsed("--model", "luna", "--repeats", "1"), root=tmp_path)

    assert code == 2 and built == [] and "MoA" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["direct", "on"])
def test_eval_agents_run_without_any_compaction(hermes, monkeypatch, tmp_path, mode):
    import run_agent

    def agent(**kw):  # stock's default: every automatic trigger, overflow recovery included, is on
        return SimpleNamespace(context_compressor=SimpleNamespace(prepared_compaction=object()),
                               compression_enabled=True, **kw)

    monkeypatch.setattr(run_agent, "AIAgent", agent)  # the agent boundary

    made = live.hermes_agent(mode, "codemode-eval-%s-x" % mode, str(tmp_path), route=ROUTE)

    assert made.compression_enabled is False  # no summary goes to auxiliary.compression's model
    assert made.context_compressor.prepared_compaction is None
    assert "compaction off" in live.describe(ROUTE) and "background compaction" not in live.describe(ROUTE)
