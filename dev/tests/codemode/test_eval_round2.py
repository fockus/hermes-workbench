"""Eval correctness from Astra review round 2 (REQ-029, REQ-030): the CLI's own model selection,
one route resolved before any attempt, pricing over every request, stock completion state, exact
task protocol, exact reference checks and finalized sessions. No model is called: agents are fakes
at the model boundary, the route resolver a stub."""

import argparse

import pytest

from codemode.eval import cli, live, run_eval, tasks


@pytest.fixture
def route(hermes, monkeypatch):
    import hermes_cli.config as config
    import hermes_cli.models as models
    import hermes_cli.runtime_provider as runtime_provider

    def use(model_cfg: dict, runtime: dict):
        monkeypatch.setattr(config, "load_config", lambda *a, **k: {"model": model_cfg})
        monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", lambda **kw: dict(runtime))
        monkeypatch.setattr(models, "get_default_model_for_provider",
                            lambda provider: {"openrouter": "catalog-default-1"}.get(provider, ""))
        return live.configured_route()

    return use


def test_a_provider_only_profile_gets_the_providers_catalog_default(route):
    found = route({"provider": "openrouter"}, {"provider": "openrouter", "base_url": "https://o/v1", "api_key": "k"})

    assert found["model"] == "catalog-default-1"


def test_a_custom_route_named_by_its_provider_sends_the_routes_own_model(route):
    found = route({"default": "my-box", "provider": "my-box"},
                  {"provider": "custom", "name": "my-box", "model": "llama-3-8b", "base_url": "http://b/v1",
                   "api_key": "k"})

    assert found["model"] == "llama-3-8b"


def parsed(*argv):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    return parser.parse_args(list(argv))


def test_a_route_error_stops_the_eval_before_any_attempt(monkeypatch, tmp_path, capsys):
    calls = []

    def broken(**kw):
        calls.append(1)
        raise RuntimeError("no credentials for provider x")

    monkeypatch.setattr(live, "configured_route", broken)

    code = cli.run(parsed("--model", "luna", "--repeats", "1", "--tasks", "s-read-port"), root=tmp_path / "runs")

    assert code == 1 and calls == [1] and "no credentials" in capsys.readouterr().out
    assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir())


class Agent:
    """Answers the port task; prices its requests as told (stock overwrites the status per request)."""

    def __init__(self, statuses=("estimated",), out=None):
        self.statuses, self.out = statuses, out
        self.session_cost_status, self.session_estimated_cost_usd = "unknown", 0.0
        self.session_input_tokens = self.session_cache_write_tokens = self.session_cache_read_tokens = 10

    def run_conversation(self, prompt):
        for status in self.statuses:  # one write per request, as agent/turn_usage.py does
            self.session_estimated_cost_usd += 0.01 if status != "unknown" else 0.0
            self.session_cost_status = status
        return self.out or {"final_response": "8431", "messages": []}

    def close(self):
        return None


def test_an_attempt_with_any_unpriced_request_has_unknown_cost(tmp_path):
    runner = live.make_runner(lambda m, s, c: Agent(statuses=("unknown", "estimated")), tmp_path)

    record = runner({"id": "s-read-port", "class": "short"}, "on")

    assert record["cost"] is None


def test_a_failed_turn_returned_as_a_result_is_a_rejected_attempt_with_its_error(tmp_path):
    out = {"final_response": "8431", "messages": [], "completed": False, "failed": True,
           "error": "provider 500 after the write"}
    runner = live.make_runner(lambda m, s, c: Agent(out=out), tmp_path)

    record = runner({"id": "s-read-port", "class": "short"}, "on")

    assert record["accepted"] is False and "provider 500" in record["error"] and record["fresh_tokens"] == 20


def test_every_eval_session_is_finalized_on_success_and_failure(tmp_path, monkeypatch, hermes):
    import hermes_cli.lifecycle as lifecycle

    finalized, made = [], []
    monkeypatch.setattr(lifecycle, "finalize_session", lambda **kw: finalized.append(kw["session_id"]) or [])

    class Broken(Agent):
        def run_conversation(self, prompt):
            raise RuntimeError("provider unreachable")

    def factory(mode, session_id, cwd):
        made.append(session_id)
        return Agent() if mode == "on" else Broken()

    run_eval([{"id": "s-read-port", "class": "short"}], live.make_runner(factory, tmp_path), repeats=1)

    assert sorted(finalized) == sorted(made) and len(made) == 2


def test_duplicate_task_ids_are_refused_before_any_agent(tmp_path, capsys):
    made = []
    every = ",".join(t.id for t in tasks.TASK_SET) + ",s-read-port"

    code = cli.run(parsed("--tasks", every), agent_factory=lambda *a: made.append(a), root=tmp_path)

    assert code == 2 and made == [] and "s-read-port" in capsys.readouterr().out


def test_file_and_user_answers_must_name_exact_identifiers(tmp_path):
    word, errors, users = tasks.by_id("s-find-word"), tasks.by_id("b-most-errors"), tasks.by_id("b-old-users")
    right = ", ".join(tasks.OLD_USERS)
    longer = ", ".join(name + "1" for name in tasks.OLD_USERS)  # three-digit ids sharing the prefix

    assert word.check("beta.py", tmp_path) and word.check("The word is in %s/src/beta.py." % tmp_path, tmp_path)
    assert not word.check("beta.txt", tmp_path) and not word.check("beta.py, or maybe zeta.rs", tmp_path)
    assert errors.check("app17.log", tmp_path) and not errors.check("app17.txt", tmp_path)
    assert users.check(right, tmp_path) and not users.check(longer, tmp_path)
