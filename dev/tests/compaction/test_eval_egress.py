"""judge-C P1: the gate's routes are pinned at dispatch and fail closed, independent of Hermes's router.

- The egress tripwire lets a request leave only to an approved provider's registry endpoint with that
  provider's approved model (AGR-059: gpt-6-luna on the Codex endpoint), and refuses a name lookup of any
  other host.
- The judge is one pinned client on its registry endpoint: one request, no fallback, no retry.
- The preflight refuses a task fallback chain, a main model outside AGR-059 and a base-URL override.
- The gate runs without the flash retry (deepseek is outside AGR-059), even when the config gains one mid-run.

Below the resolver the only fake is the HTTP transport (``httpx`` send), inside ``cq_offline.offline()``:
nothing leaves the machine. ``HERMES_HOME`` is private (conftest); credentials are fake.
"""
import base64
import contextlib
import json
import socket
import time

import cq_contract as cq
import httpx
import pytest
from cq_eval_world import applied_config, judged, model, state_db  # noqa: F401
from cq_int_world import private_home
from cq_offline import offline

from compaction.eval import egress, live, probes, run

FLASH, ASTRA, LUNA = "deepseek-v4.1-flash", "gpt-6.2-astra", "gpt-6-luna"
GO_URL, CODEX_URL = "https://opencode.ai/zen/go/v1", "https://chatgpt.com/backend-api/codex"
LIVE_SHAPED = ("model:\n  provider: openai-codex\n  default: gpt-6-luna\n"
               "fallback_providers:\n  - provider: opencode-go\n    model: kimi-k3.1-pro\n"
               "  - provider: opencode-go\n    model: glm-5.3\n"
               "auxiliary:\n  compression:\n    provider: openai-codex\n    model: gpt-6-luna\n"
               "    fallback_chain:\n      - provider: opencode-go\n        model: kimi-k3.1-pro\n"
               "  goal_judge:\n    provider: openai-codex\n    model: gpt-6-luna\n"
               "    fallback_chain:\n      - provider: opencode-go\n        model: glm-5.3\n")


def _model(request):
    try:
        return json.loads(request.content).get("model")
    except Exception:  # noqa: BLE001 -- a fake transport records what it can
        return None


@contextlib.contextmanager
def failing_transport(status=500):
    """Every request that reaches the transport is recorded as (host, model) and answered ``status``."""
    seen, send, asend = [], httpx.Client.send, httpx.AsyncClient.send

    def fake(self, request, **kwargs):
        seen.append((request.url.host, _model(request)))
        return httpx.Response(status, json={"error": {"message": "fake upstream failure"}}, request=request)

    async def afake(self, request, **kwargs):
        return fake(self, request, **kwargs)

    httpx.Client.send, httpx.AsyncClient.send = fake, afake
    try:
        with offline():
            yield seen
    finally:
        httpx.Client.send, httpx.AsyncClient.send = send, asend


def post(url, model_name):
    with httpx.Client() as client:
        return client.post(url, json={"model": model_name, "messages": []})


def codex_login(home):
    """A fake Codex login in the private home, its access token valid for an hour (no refresh)."""
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    token = "%s.%s.sig" % (part({"alg": "none"}), part({"exp": int(time.time()) + 3600, "sub": "test"}))
    (home / "auth.json").write_text(json.dumps({"version": 1, "providers": {"openai-codex": {
        "tokens": {"access_token": token, "refresh_token": "fake-refresh"}, "last_refresh": "2026-11-22T00:00:00Z"}}}))


def test_the_approved_endpoints_are_luna_on_the_codex_registry_endpoint_only():
    assert live.approved_endpoints() == {CODEX_URL: LUNA}


@pytest.mark.parametrize("url, model_name", [
    (GO_URL + "/chat/completions", FLASH),  # the former AGR-008 judge route
    (CODEX_URL + "/responses", ASTRA),  # the former AGR-008 compression model on the gate's host
    (CODEX_URL + "/responses", FLASH),  # flash on the gate's host
    (GO_URL + "/chat/completions", LUNA),  # the gate's model on another provider's endpoint
    ("https://judge.example/v1/chat/completions", LUNA),  # a base_url override
], ids=["flash on opencode-go", "astra on codex", "flash on codex", "luna on opencode-go", "base url override"])
def test_the_tripwire_refuses_a_request_outside_the_approved_routes(url, model_name):
    with failing_transport() as seen, egress.tripwire(live.approved_endpoints()) as counts:
        with pytest.raises(egress.EgressRefused):
            post(url, model_name)

    assert seen == [], "refused before any bytes were sent"
    assert counts[("refused", httpx.URL(url).host, model_name)] == 1


def test_the_tripwire_lets_the_approved_routes_through_and_counts_them():
    with failing_transport() as seen, egress.tripwire(live.approved_endpoints()) as counts:
        post(CODEX_URL + "/responses", LUNA)
        post(CODEX_URL + "/responses", LUNA)

    assert seen == [("chatgpt.com", LUNA)] * 2
    assert counts == {("sent", "chatgpt.com", LUNA): 2}


def test_the_tripwire_refuses_a_name_lookup_of_any_other_host():
    with offline(), egress.tripwire(live.approved_endpoints()):
        with pytest.raises(socket.gaierror, match="egress"):
            socket.getaddrinfo("elsewhere.example", 443)


@pytest.mark.parametrize("task", ["compression", run.JUDGE_TASK])
def test_a_primary_failure_with_live_shaped_fallbacks_sends_nothing_off_the_approved_routes(
        task, monkeypatch, tmp_path):
    """Hermes's recovery ladder tries the task chain, the fallback providers and the main model; each
    request outside AGR-059 is refused and the primary's failure stands."""
    from agent.auxiliary_client import call_llm

    codex_login(private_home(monkeypatch, tmp_path, LIVE_SHAPED))
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "fake-go-key")
    with failing_transport() as seen, egress.tripwire(live.approved_endpoints()) as counts:
        with pytest.raises(Exception):
            call_llm(task=task, messages=[{"role": "user", "content": "summarise"}], max_tokens=10)

    approved = {("chatgpt.com", LUNA)}
    assert seen and set(seen) <= approved, "the primary was tried; nothing else reached the transport"
    refused = {(host, m) for kind, host, m in counts if kind == "refused"}
    assert refused & {("opencode.ai", "kimi-k3.1-pro"), ("opencode.ai", "glm-5.3")}, "a fallback was refused"


def test_the_judge_sends_one_request_on_its_pinned_client_and_a_failure_leaves_the_category_unscored(
        monkeypatch, tmp_path):
    codex_login(private_home(monkeypatch, tmp_path, LIVE_SHAPED))
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "fake-go-key")
    full = probes.Session([{"role": "user", "content": "GOAL: port"}], "s1")
    with failing_transport() as seen, egress.tripwire(live.approved_endpoints()):
        verdict = run.LiveModel().grade(full, "goal", "port")

    assert verdict is None, "an exception leaves the category unscored, so the gate refuses"
    assert seen == [("chatgpt.com", LUNA)], "one request: no fallback chain, no main model, no retry"


def test_the_judge_refuses_a_base_url_override_before_any_request(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path, LIVE_SHAPED)
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "fake-go-key")
    monkeypatch.setenv("HERMES_CODEX_BASE_URL", "https://judge.example/v1")
    with failing_transport() as seen:
        with pytest.raises(live.RouteRefused):
            live.ask("Question?")

    assert seen == []


def test_a_judge_client_at_a_proxy_url_is_refused_and_its_password_reaches_no_log(monkeypatch, caplog):
    import logging
    from types import SimpleNamespace

    import agent.auxiliary_client as aux

    client = SimpleNamespace(base_url="https://user:dummy-proxy-password@proxy.example.test/codex/")
    monkeypatch.setattr(aux, "resolve_provider_client", lambda provider, model=None, **kw: (client, model))
    full = probes.Session([{"role": "user", "content": "GOAL: port"}], "s1")
    with caplog.at_level(logging.WARNING):
        verdict = run.LiveModel().grade(full, "goal", "port")

    assert verdict is None and "RouteRefused" in caplog.text and CODEX_URL in caplog.text
    assert "dummy-proxy-password" not in caplog.text


PREFLIGHT = {
    "a compression fallback chain": ("auxiliary", "compression", "fallback_chain", [{"provider": "opencode-go"}]),
    "a judge fallback chain": ("auxiliary", run.JUDGE_TASK, "fallback_chain", [{"provider": "opencode-go"}]),
    "another main provider": ("model", None, "provider", "opencode-go"),
    "another main model": ("model", None, "default", "kimi-k3.1-pro"),
    "astra as the main model": ("model", None, "default", ASTRA),
}


@pytest.mark.parametrize("change", list(PREFLIGHT.values()), ids=list(PREFLIGHT))
def test_the_preflight_refuses_a_fallback_chain_or_another_main_model(state_db, capsys, change):  # noqa: F811
    config = applied_config()
    section, task, key, value = change
    (config[section][task] if task else config[section])[key] = value
    with cq.fake_llm(model("## Goal\nx")) as calls, judged(model("## Goal\nx")) as asked:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=config)

    assert code == 2 and calls == [] and asked == [], "no model call"
    assert "AGR-059" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["OPENCODE_GO_BASE_URL", "HERMES_CODEX_BASE_URL"])
def test_the_preflight_refuses_a_base_url_override_in_the_environment(state_db, capsys, monkeypatch, name):  # noqa: F811
    monkeypatch.setenv(name, "https://elsewhere.example/v1")
    with cq.fake_llm(model("## Goal\nx")) as calls, judged(model("## Goal\nx")) as asked:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=applied_config())

    assert code == 2 and calls == [] and asked == []
    assert name in capsys.readouterr().err


def test_the_gate_never_retries_on_flash_even_when_the_config_routes_it_during_the_run(
        state_db, monkeypatch, tmp_path):  # noqa: F811
    private_home(monkeypatch, tmp_path, "auxiliary:\n  goal_judge:\n    provider: opencode-go\n"
                 "    model: deepseek-v4.1-flash\n")
    summary = model("## Goal\nport")

    def primary_fails(n, kwargs):
        if kwargs.get("task") == "compression" and kwargs.get("model") != FLASH:
            raise RuntimeError("upstream 503 from summary provider")
        return summary(n, kwargs)

    with cq.fake_llm(primary_fails) as calls, judged(summary):
        run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=applied_config())

    assert calls and not [c for c in calls if c.get("model") == FLASH], "AGR-059: no deepseek retry"


def test_the_route_counts_are_printed_when_the_run_fails_after_its_requests(state_db, capsys, monkeypatch):  # noqa: F811
    """P5 (AGR-028): a late failure (a scripted task's OSError) still leaves the run's egress evidence."""
    def task_fails_after_a_request(task, compaction, **route):
        post(CODEX_URL + "/responses", LUNA)
        raise OSError("no temporary folder")

    monkeypatch.setattr(run.tasks, "run_task", task_fails_after_a_request)
    with failing_transport(), cq.fake_llm(model("## Goal\nx")), judged(model("## Goal\nx")):
        with pytest.raises(OSError):
            run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "2"],
                     config=applied_config(), task_route=lambda: {})

    assert "egress sent: chatgpt.com model %s: 1 request(s)" % LUNA in capsys.readouterr().out


def test_a_redirect_is_never_followed_from_an_approved_route():
    """P5 (AGR-028): a guarded send never follows a redirect to another (host, model) pairing."""
    hops = []

    def handler(request):
        hops.append(request.url.host)
        return httpx.Response(307, headers={"Location": CODEX_URL + "/chat/completions"})

    with egress.tripwire(live.approved_endpoints()):
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            response = client.post(CODEX_URL + "/responses", json={"model": LUNA, "messages": []})

    assert response.status_code == 307 and hops == ["chatgpt.com"]
