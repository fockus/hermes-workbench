"""The live side of the gate command (Astra review round 1): routes checked before the first model call,
outbound transcripts and references redacted strictly, reference facts taken from bounded chunks that
cover the whole history (a malformed or incomplete reference leaves its category unscored), and the
scripted tasks on the main route resolved the way the CLI resolves it. Fakes: ``call_llm`` and a local
OpenAI-compatible endpoint; every non-local connection is refused (``cq_offline``).
"""
import json
import re

import cq_contract as cq
import pytest
from cq_eval_world import JUDGE_ROUTE, applied_config, codex_transport, judged, local_route, model, tagged
from cq_offline import offline, only_tasks

from compaction.eval import probes, run

CATEGORIES = probes.CATEGORIES
KEY = "sk-proj-" + "Ab3dEf6hIj9lMn2pQr5tUv8xYz1bCd4fGh7jKl0n"
MIDDLE = KEY[6:-4]


def leaked(text):
    return [MIDDLE[i:i + 4] for i in range(len(MIDDLE) - 3) if MIDDLE[i:i + 4] in text]


def answers(**values):
    return json.dumps({c: values.get(c, "nothing") for c in CATEGORIES})


def test_a_missing_judge_route_refuses_before_any_model_call(state_db, capsys):
    config = applied_config()
    del config["auxiliary"][run.JUDGE_TASK]
    with cq.fake_llm(model("## Goal\nx")) as calls:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=config)

    assert code == 2 and calls == [], "no model call before the routes are known"
    assert run.JUDGE_TASK in capsys.readouterr().err


WRONG_ROUTES = {
    "judge provider": ("auxiliary", run.JUDGE_TASK, "provider", "openrouter"),
    "judge model astra": ("auxiliary", run.JUDGE_TASK, "model", "gpt-6.2-astra"),
    "judge model flash": ("auxiliary", run.JUDGE_TASK, "model", "deepseek-v4.1-flash"),
    "judge endpoint": ("auxiliary", run.JUDGE_TASK, "base_url", "https://elsewhere.example/v1"),
    "compression provider": ("auxiliary", "compression", "provider", "opencode-go"),
    "compression model astra": ("auxiliary", "compression", "model", "gpt-6.2-astra"),
    "compression model flash": ("auxiliary", "compression", "model", "deepseek-v4.1-flash"),
}
FORMER_ROUTES = {"compression": ("openai-codex", "gpt-6.2-astra"), run.JUDGE_TASK: ("opencode-go", "deepseek-v4.1-flash")}


@pytest.mark.parametrize("change", list(WRONG_ROUTES.values()), ids=list(WRONG_ROUTES))
def test_a_route_outside_the_agreed_allow_list_refuses_before_any_model_call(state_db, capsys, change):
    """AGR-059: compaction and judge both on gpt-6-luna via openai-codex only."""
    config = applied_config()
    *path, key, value = change
    config[path[0]][path[1]][key] = value
    with cq.fake_llm(model("## Goal\nx")) as calls:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=config)

    assert code == 2 and calls == [], "no model call on a route outside AGR-059"
    assert "AGR-059" in capsys.readouterr().err


def test_the_former_agr_008_routes_are_refused_before_any_model_call(state_db, capsys):
    config = applied_config()
    for task, (provider, name) in FORMER_ROUTES.items():
        config["auxiliary"][task] = {"provider": provider, "model": name}
    with cq.fake_llm(model("## Goal\nx")) as calls:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=config)

    err = capsys.readouterr().err
    assert code == 2 and calls == []
    assert "gpt-6.2-astra via openai-codex, AGR-059 allows only gpt-6-luna via openai-codex" in err
    assert "deepseek-v4.1-flash via opencode-go, AGR-059 allows only gpt-6-luna via openai-codex" in err


def test_every_judge_answer_and_compression_request_of_a_gate_run_goes_to_luna(state_db, capsys, monkeypatch, tmp_path):
    """AGR-059 in a fake gate run: luna is in an isolated Hermes config (fake Codex login) and Hermes resolves
    every route itself; only the HTTP transport is fake. Each request of both compressors and of the judge
    (probes, references, grades) goes to the Codex host with gpt-6-luna, and the report names the route."""
    import yaml
    from cq_int_world import private_home
    from test_eval_egress import codex_login
    from test_eval_gate import SUMMARY

    codex_login(private_home(monkeypatch, tmp_path, yaml.safe_dump(applied_config())))
    active, sent = [], []
    for name in ("_stock", "_quality"):
        monkeypatch.setattr(run, name, tagged(getattr(run, name), name, active))

    def reply(body):
        text = json.dumps(body.get("input"))
        sent.append(active[-1] if active else "judge")
        if active:
            return SUMMARY
        return "YES" if "Reply YES or NO" in text else json.dumps({c: "port the module; " + text[-200:] for c in CATEGORIES})

    with codex_transport(reply) as seen:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"])

    out = capsys.readouterr().out
    assert code == 0, out[-2000:]
    assert set(sent) == {"_stock", "_quality", "judge"}, "both compressors and the judge sent requests"
    assert seen and set(seen) == {("chatgpt.com", "gpt-6-luna")}
    assert "routes: compression, probes, judge and scripted tasks on gpt-6-luna via openai-codex (AGR-059)" in out


@pytest.mark.parametrize("change", [{"base_url": "https://user:dummy-proxy-password@proxy.example.test/codex"},
                                    {"provider": "openrouter"}], ids=["a pool entry's own base url", "another provider"])
def test_scripted_tasks_off_the_codex_registry_endpoint_refuse_before_any_model_call(
        state_db, capsys, monkeypatch, tmp_path, change):
    """The scripted tasks' real route, resolved as the CLI resolves it, must be luna at the Codex registry
    endpoint (AGR-059), checked before any session is evaluated; the refusal names no resolved URL."""
    import hermes_cli.runtime_provider
    import yaml
    from cq_int_world import private_home

    private_home(monkeypatch, tmp_path, yaml.safe_dump(applied_config()))

    runtime = {"provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex", "api_key": "fake-key",
               "api_mode": "codex_responses", **change}
    monkeypatch.setattr(hermes_cli.runtime_provider, "resolve_runtime_provider", lambda **kw: dict(runtime))
    ran = []
    monkeypatch.setattr(run.tasks, "run_task", lambda task, compaction, **route: ran.append(route) or {
        "passed": True, "compactions": 1})
    with cq.fake_llm(model("## Goal\nx")) as calls, judged(model("## Goal\nx")) as asked:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "2"], config=applied_config())

    err = capsys.readouterr().err
    assert code == 2 and calls == [] and asked == [] and ran == [], "no model call before the real route is known"
    assert ("AGR-059 allows only https://chatgpt.com/backend-api/codex" in err) or "resolves to openrouter" in err
    assert "no model was called" in err and "dummy-proxy-password" not in err


def test_any_flash_retry_route_refuses_before_any_model_call(state_db, capsys):
    config = applied_config()
    config["fallback_providers"] = [{"provider": "openrouter", "model": "deepseek-v4.1-flash"}]
    with cq.fake_llm(model("## Goal\nx")) as calls:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0"], config=config)

    assert code == 2 and calls == [] and "retry" in capsys.readouterr().err


def test_outbound_transcripts_and_reference_answers_hold_no_part_of_a_secret():
    sent = []

    def ask(prompt):
        sent.append(prompt)
        return answers(goal="the key is " + KEY) if "JSON" in prompt else "YES"

    live = run.LiveModel(ask)
    full = probes.Session([{"role": "user", "content": "GOAL: rotate %s now" % KEY}], "s1")
    live.grade(full, "goal", live.answer(full, "goal"))

    assert len(sent) == 3 and all(leaked(p) == [] for p in sent), "context, reference and candidate redacted"


def test_reference_facts_come_from_bounded_chunks_covering_the_whole_history():
    sent = []

    def ask(prompt):
        sent.append(prompt)
        if "JSON" in prompt:
            return answers(goal="MIDDLE-FACT seen" if "MIDDLE-FACT" in prompt else "nothing here")
        return "YES"

    filler = [{"role": "assistant", "content": "x" * 1000} for _ in range(300)]
    full = probes.Session(filler + [{"role": "user", "content": "MIDDLE-FACT: the goal"}] + filler, "s1")
    assert run.LiveModel(ask).grade(full, "goal", "candidate") is True

    probes_sent, judge = sent[:-1], sent[-1]
    assert len(probes_sent) >= 3 and all(len(p) <= run.CONTEXT_CHARS + 2_000 for p in probes_sent)
    assert sum("MIDDLE-FACT" in p for p in probes_sent) == 1 and "MIDDLE-FACT seen" in judge


@pytest.mark.parametrize("reply", ["no json at all", json.dumps({"goal": "only one key"}),
                                   json.dumps({c: 3 for c in CATEGORIES})])
def test_a_malformed_or_incomplete_reference_leaves_its_category_unscored(reply):
    live = run.LiveModel(lambda prompt: reply if "JSON" in prompt else "YES")
    full = probes.Session([{"role": "user", "content": "GOAL: port"}], "s1")

    assert live.grade(full, "goal", "port") is None
    verdicts = run.session_verdicts([full] * 10, lambda m: m, lambda m, c: "port", live.grade)
    assert "goal" not in run.shares(verdicts) and any("goal: not scored" in r for r in run.gate(verdicts, verdicts, 1.0))


def test_scripted_tasks_take_the_main_route_the_cli_resolves_and_nothing_leaves_the_machine(
        state_db, capsys, monkeypatch, tmp_path):
    from cq_fake_provider import FakeProvider, scripted_reader

    readers = iter(scripted_reader, None)
    with FakeProvider(lambda messages: provider.policy(messages)) as provider:
        provider.policy = next(readers)
        home = tmp_path / "hermes"
        home.mkdir()
        (home / "config.yaml").write_text(
            "model:\n  default: test-model\n  provider: custom\n  base_url: %s\n  api_key: test-key\n"
            "auxiliary:\n  compression:\n    context_length: 272000\n  title_generation:\n    enabled: true\n"
            % provider.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        summary = "## Goal\nport\n## Constraints & Preferences\nnone\n## Key Decisions\nnone\n"
        responder = model(summary)
        local_route(monkeypatch, provider)
        with offline() as refused, cq.fake_llm(only_tasks({"compression": lambda kw: responder(0, kw)}, refused)), \
                judged(responder):
            real_run_task = run.tasks.run_task

            def fresh_reader_per_run(task, compaction, **route):
                provider.policy = next(readers)
                return real_run_task(task, compaction, **route)

            monkeypatch.setattr(run.tasks, "run_task", fresh_reader_per_run)
            # the local fake is off the registry endpoint, so the CLI-resolved route is handed in unchecked
            code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "2"],
                            config=applied_config(), task_route=run.cli_route)

    out, err = capsys.readouterr()
    assert code == 0, err[-2000:]
    assert re.search(r"task collect-codes: with compaction (passed|failed) \(\d+ compactions\); without passed", out)
    chats = [r for r in provider.requests if "messages" in r]  # not the endpoint's model-metadata lookups
    assert chats and {r.get("model") for r in chats} == {"test-model"}, "the configured main model"
    assert [r for r in refused if r[0] != "call_llm"] == [], "no connection left the machine"
    assert JUDGE_ROUTE["model"] not in str(refused)


def test_a_judge_request_over_the_context_bound_is_not_sent_and_leaves_the_category_unscored():
    """Astra round 2 (live.py:130): chunk answers joined for the judge stay within the bound, or the
    category goes unscored; no request longer than the bound is sent."""
    sent = []

    def ask(prompt):
        sent.append(prompt)
        return answers(goal="g" * 30_000) if "JSON" in prompt else "YES"

    filler = [{"role": "assistant", "content": "x" * 1000} for _ in range(1500)]
    full = probes.Session([{"role": "user", "content": "GOAL: port"}] + filler, "s1")

    assert run.LiveModel(ask).grade(full, "goal", "port") is None
    assert len(sent) >= 7 and all(len(p) <= run.CONTEXT_CHARS + 2_000 for p in sent)


def test_a_credential_known_by_its_key_or_line_inside_a_json_field_reaches_no_outbound_prompt():
    """judge-C P2: key-aware decoded redaction on every outbound transcript (probe, each reference chunk,
    judge). Synthetic opaque credentials: under ``api_key`` in a tool output, on an ``API_KEY=`` line inside
    an output field, on a ``token:`` line of ``write_file`` content, and as the array value of an ``x-api-key``
    header (P5 / AGR-028: a credential key's whole value, whatever its JSON type)."""
    secrets = ["Zq4" + "Xb7Lm2Nw9Kd3Rp6Tv1Hs8Jf5Gc0Ya4Ue7Io2Pq", "Mn8" + "Bv3Cx6Za9Ls2Kd5Jf8Hg1Qw4Er7Ty0Ui3Op6As",
               "Pl0" + "Ok9Ij8Uh7Yg6Tf5Rd4Es3Wa2Qz1Xs0Cd9Vf8Bg", "Yt6" + "Rd2Wc8Vn4Bm1Lk7Jh3Gf9Ds5Ap0Zx6Qe2Ur8Io"]
    rows = [{"role": "user", "content": "GOAL: rotate the keys"},
            cq.tool_call("a", "terminal", {"command": "cat creds.json"}),
            cq.tool_result("a", json.dumps({"api_key": secrets[0], "region": "eu"})),
            cq.tool_call("b", "terminal", {"command": "env"}),
            cq.tool_result("b", json.dumps({"output": "PATH=/bin\nAPI_KEY=%s\nHOME=/h" % secrets[1], "exit_code": 0})),
            cq.tool_call("c", "write_file", {"path": ".env", "content": "token: %s\nmode=prod\n" % secrets[2]}),
            cq.tool_result("c", "{}"),
            cq.tool_call("d", "terminal", {"command": "curl -v"}),
            cq.tool_result("d", json.dumps({"request": {"headers": {"x-api-key": [secrets[3]]}}, "status": 200}))]
    filler = [{"role": "assistant", "content": "x" * 1000} for _ in range(250)]
    full = probes.Session(rows + filler + rows, "s1")
    sent = []

    def ask(prompt):
        sent.append(prompt)
        return answers(goal="rotate") if "JSON" in prompt else "YES"

    live = run.LiveModel(ask)
    live.grade(full, "goal", live.answer(full, "goal"))

    assert sum("part " in p and "JSON" in p for p in sent) >= 2, "at least two reference chunks"
    middles = [s[6:-4] for s in secrets]
    assert [(i, m[k:k + 4]) for i, p in enumerate(sent) for m in middles for k in range(len(m) - 3)
            if m[k:k + 4] in p] == []
