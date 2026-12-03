"""AGR-052: the synthetic sessions are generated on the cheapest Codex-subscription model, gpt-6-luna via
openai-codex; since AGR-059 the AGR-008 gate compresses and judges on luna too, so astra is refused everywhere.

The route resolver and the HTTP transport are the only fakes; nothing leaves the machine.
"""
import cq_synth_world
import httpx
import pytest
from cq_eval_world import applied_config
from cq_synth_world import FakeAgent
from test_eval_egress import ASTRA, CODEX_URL, failing_transport, post

from compaction.eval import egress, live, synth

LUNA, SOL = "gpt-6-luna", "gpt-6.2-sol"

nothing_leaves_the_machine = cq_synth_world.nothing_leaves_the_machine


@pytest.fixture
def resolver(monkeypatch):
    """The CLI's route resolution with a fake codex runtime; records the model it resolves for."""
    import hermes_cli.config
    import hermes_cli.runtime_provider

    asked, runtime = [], {"provider": "openai-codex", "base_url": CODEX_URL, "api_key": "fake-key",
                          "api_mode": "codex_responses"}
    monkeypatch.setattr(hermes_cli.config, "load_config_readonly",
                        lambda: {"model": {"provider": "openai-codex", "default": ASTRA}})

    def resolve(target_model=None, **kwargs):
        asked.append(target_model)
        return dict(runtime)
    monkeypatch.setattr(hermes_cli.runtime_provider, "resolve_runtime_provider", resolve)
    return asked, runtime


def generate(tmp_path, made, check=None):
    return synth.main(["generate", "--db", str(tmp_path / "s.db"), "--sessions", "12"], config=applied_config(),
                      make_agent=lambda options: FakeAgent(options, made, check=check))


def test_the_generators_agents_run_on_luna_via_codex_and_the_bounds_name_it(tmp_path, resolver, capsys):
    asked, _ = resolver
    made, sends = [], []

    def under_the_generators_tripwire():
        sends.append(post(CODEX_URL + "/responses", LUNA).status_code)
        with pytest.raises(egress.EgressRefused):
            post(CODEX_URL + "/responses", SOL)

    with failing_transport() as seen:
        code = generate(tmp_path, made, check=under_the_generators_tripwire)

    first = capsys.readouterr().out.splitlines()[0]
    assert code == 0 and len(made) == 12 and asked == [LUNA]
    assert {(o["provider"], o["model"], o["base_url"]) for o in made} == {("openai-codex", LUNA, CODEX_URL)}
    assert "on %s via openai-codex" % LUNA in first and "at most" in first
    assert sends and set(sends) == {500} and set(seen) == {(httpx.URL(CODEX_URL).host, LUNA)}


def test_a_generation_route_off_openai_codex_is_refused_before_any_agent(tmp_path, resolver, capsys):
    _, runtime = resolver
    runtime["provider"] = "openrouter"
    made = []

    code = generate(tmp_path, made)

    assert code == 2 and made == [] and "no model was called" in capsys.readouterr().err


def test_a_generation_route_at_a_proxy_base_url_is_refused_before_any_agent(tmp_path, resolver, capsys):
    _, runtime = resolver
    runtime["base_url"] = "https://user:dummy-proxy-password@proxy.example.test/codex"
    made = []

    code = generate(tmp_path, made)

    err = capsys.readouterr().err
    assert code == 2 and made == [] and not (tmp_path / "s.db").exists()
    assert "no model was called" in err and "dummy-proxy-password" not in err


def test_the_generators_tripwire_allows_luna_and_refuses_sol_and_astra_on_the_codex_endpoint():
    with failing_transport() as seen, egress.tripwire(live.generation_endpoints()) as counts:
        post(CODEX_URL + "/responses", LUNA)
        for refused in (SOL, ASTRA):
            with pytest.raises(egress.EgressRefused):
                post(CODEX_URL + "/responses", refused)

    host = httpx.URL(CODEX_URL).host
    assert seen == [(host, LUNA)] and counts[("refused", host, SOL)] == counts[("refused", host, ASTRA)] == 1


def test_the_gates_tripwire_allows_luna_and_refuses_astra():
    assert live.approved_endpoints() == {CODEX_URL: LUNA}
    with failing_transport() as seen, egress.tripwire(live.approved_endpoints()):
        post(CODEX_URL + "/responses", LUNA)
        with pytest.raises(egress.EgressRefused):
            post(CODEX_URL + "/responses", ASTRA)

    assert seen == [(httpx.URL(CODEX_URL).host, LUNA)]
