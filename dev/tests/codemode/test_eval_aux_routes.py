"""No auxiliary model outside the eval route (AGR-059, track CE2): both eval arms run on a toolset
allowlist with no tool that calls an auxiliary model off the route, no fallback chain, and the agent-level
auxiliary steps off. A real stock AIAgent, stock ``toolsets.resolve_toolset`` and stock ``load_config``
on the temporary HERMES_HOME of conftest's ``isolated_home``; only the model transport is faked."""

from unittest.mock import MagicMock, patch

import pytest
import yaml

LUNA = {"model": "gpt-6-luna", "provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex",
        "api_key": "stub-key", "api_mode": "codex_responses"}
ROUTE = "openai-codex/gpt-6-luna"
# terminal and execute_code: the smart-approval classifier is its own call_llm, outside the send cap
AUX_CALLERS = ("vision_analyze", "mcp_", "text_to_speech", "kanban_", "computer_use", "browser_", "terminal",
               "execute_code")


def _config(home, cfg):
    from hermes_cli.config import load_config

    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    return load_config()


def _agent(live, home, mode):
    (home / "logs").mkdir(exist_ok=True)
    with patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()), \
            patch("agent.model_metadata.fetch_model_metadata", return_value={}):
        return live.hermes_agent(mode, "codemode-eval-%s-ce2" % mode, str(home), route=LUNA)


@pytest.fixture
def eval_modules(hermes):
    from codemode.eval import aux_routes, live

    return aux_routes, live  # imported before the stock plugin load takes the repo off sys.path


@pytest.fixture
def stock(eval_modules, monty, monkeypatch):
    from cm_stock import StockHermes

    hermes = StockHermes(monkeypatch, "codemode")  # the codemode tool registered as a live load registers it
    yield hermes
    hermes.close()


@pytest.mark.parametrize("mode", ["direct", "on"])
def test_eval_agent_tools_never_include_an_aux_caller(stock, eval_modules, isolated_home, mode):
    import toolsets

    aux_routes, live = eval_modules
    agents = {m: _agent(live, isolated_home, m) for m in ("direct", "on")}
    names = set(agents[mode].valid_tool_names)

    assert agents[mode].enabled_toolsets == aux_routes.toolsets(mode)
    assert names and not [n for n in names if n.startswith(AUX_CALLERS)]
    assert {"read_file", "write_file"} <= names and "delegate_task" not in names
    codemode_tools = set(toolsets.resolve_toolset("codemode"))
    assert codemode_tools and set(agents["on"].valid_tool_names) - set(agents["direct"].valid_tool_names) == codemode_tools
    assert not set(agents["direct"].valid_tool_names) - set(agents["on"].valid_tool_names)


SMART_OPENCODE = {"auxiliary": {"approval": {"provider": "opencode-go", "model": "deepseek-v4.1-flash"}},
                  "approvals": {"mode": "smart"}}
FALLBACK = [{"provider": "openrouter", "model": "x/y"}]
REFUSED = {  # case: (task, toolsets, config, where the task would go)
    "vision-auto": ("vision", ["vision"], {"auxiliary": {"vision": {"provider": "auto"}}}, "auto"),
    "approval-pinned": ("approval", ["terminal"], SMART_OPENCODE, "opencode-go/deepseek-v4.1-flash"),
    "approval-fallback": ("approval", ["terminal"], {"approvals": {"mode": "smart"}, "fallback_providers": FALLBACK},
                          "fallback_providers"),
    "tts": ("tts_audio_tags", ["tts"], {"auxiliary": {"tts_audio_tags": {"provider": "opencode-go"}}}, "opencode-go"),
    "kanban": ("goal_judge", ["kanban"], {"auxiliary": {"goal_judge": {"provider": "openrouter", "model": "x/y"}}},
               "openrouter/x/y"),
    "session-search": ("title_generation", ["session_search"], {}, "session_search"),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_aux_problem_names_the_task_and_route(eval_modules, isolated_home, case):
    aux_routes, _ = eval_modules
    task, toolsets, cfg, where = REFUSED[case]

    problem = aux_routes.aux_problem(LUNA, toolsets, _config(isolated_home, cfg))

    assert problem and task in problem and ROUTE in problem and where in problem, problem


def test_aux_problem_has_no_compression_caller_in_either_arm(eval_modules, isolated_home):
    aux_routes, _ = eval_modules
    cfg = _config(isolated_home, {"auxiliary": {"compression": {"model": "gpt-6.2-astra"}}, "approvals": {"mode": "off"}})

    assert [aux_routes.aux_problem(LUNA, aux_routes.toolsets(m), cfg) for m in ("direct", "on")] == [None, None]


def test_aux_problem_passes_the_terminal_tool_under_manual_approvals(eval_modules, isolated_home):
    aux_routes, _ = eval_modules
    cfg = _config(isolated_home, {**SMART_OPENCODE, "approvals": {"mode": "manual"}})

    assert aux_routes.aux_problem(LUNA, ["terminal"], cfg) is None
    smart = _config(isolated_home, SMART_OPENCODE)
    assert "approval" in (aux_routes.aux_problem(LUNA, ["terminal"], smart) or "")


def test_eval_arms_reach_no_approval_classifier_under_smart_approvals(eval_modules, isolated_home):
    aux_routes, _ = eval_modules
    cfg = _config(isolated_home, SMART_OPENCODE)  # the classifier would go to opencode-go, past the send cap

    assert [aux_routes.aux_problem(LUNA, aux_routes.toolsets(m), cfg) for m in ("direct", "on")] == [None, None]


def test_aux_problem_never_prints_the_aux_base_url(eval_modules, isolated_home):
    aux_routes, _ = eval_modules
    url = "https://user:s3cret@aux.example/v1?key=t0ken"
    cfg = _config(isolated_home, {"approvals": {"mode": "smart"},
                                  "auxiliary": {"approval": {"provider": "custom", "base_url": url}}})

    problem = aux_routes.aux_problem(LUNA, ["terminal"], cfg) or ""

    assert "approval" in problem and "base_url" in problem and "s3cret" not in problem and "t0ken" not in problem


def test_aux_problem_passes_an_auto_approval_that_follows_the_eval_route(eval_modules, isolated_home):
    aux_routes, _ = eval_modules
    default = _config(isolated_home, {"approvals": {"mode": "smart"}})  # stock default: approval provider auto
    auto = _config(isolated_home, {"approvals": {"mode": "smart"},  # stock: model auto is no override
                                   "auxiliary": {"approval": {"provider": "auto", "model": "auto"}}})

    assert [aux_routes.aux_problem(LUNA, ["terminal"], cfg) for cfg in (default, auto)] == [None, None]


def test_eval_agent_has_no_fallback_chain(eval_modules, isolated_home):
    _config(isolated_home, {"fallback_providers": [{"provider": "openrouter", "model": "x/y"}],
                            "compression": {"micro_compact": True}})

    agent = _agent(eval_modules[1], isolated_home, "on")

    assert agent._fallback_chain == [] and agent._fallback_model is None
    assert agent._session_db is None and agent._memory_manager is None and agent.skip_background_review
    assert agent.compression_enabled is False and agent.context_compressor._micro_compact_enabled is False


def _eval(monkeypatch, isolated_home, cfg):
    """``hermes codemode eval --model luna --repeats 1`` on a faked luna route: every agent the eval
    would build is recorded and refused, so nothing reaches a model."""
    from codemode.eval import cli as eval_cli
    from codemode.eval import live, route_choice
    from test_eval_preflight import eval_args

    _config(isolated_home, cfg)
    built = []

    def factory(*args, **kwargs):
        built.append(args)
        raise RuntimeError("no model in tests")

    monkeypatch.setattr(route_choice, "resolve", lambda name, configured: dict(LUNA))
    monkeypatch.setattr(live, "hermes_agent", factory)
    # eval_cli.run is what codemode.cli.run hands the eval to once Monty answers and the tool is registered
    code = eval_cli.run(eval_args("--model", "luna", "--repeats", "1", "--tasks", "s-read-port"),
                        root=isolated_home / "runs", preflight=lambda factory, root: None)
    return code, built


@pytest.mark.parametrize("case", ["approval-pinned", "approval-fallback"])
def test_eval_refuses_before_building_any_agent_when_an_aux_task_leaves_the_route(
        eval_modules, monkeypatch, isolated_home, capsys, case):
    from codemode.eval import aux_routes

    task, _, cfg, where = REFUSED[case]
    # the arms carry no aux caller of their own; terminal back in proves the preflight still refuses one
    monkeypatch.setattr(aux_routes, "EVAL_TOOLSETS", ("file", "terminal"))

    code, built = _eval(monkeypatch, isolated_home, cfg)

    out = capsys.readouterr().out
    assert code == 2 and built == []
    assert "codemode eval: auxiliary task %s" % task in out and where in out and "eval bounds" not in out


def test_eval_starts_when_every_aux_task_stays_on_the_route(eval_modules, monkeypatch, isolated_home, capsys):
    code, built = _eval(monkeypatch, isolated_home, {"approvals": {"mode": "smart"}})

    out = capsys.readouterr().out
    assert code == 1 and len(built) == 2  # both arms reached their (refusing) agent factory
    route_line = next(line for line in out.splitlines() if line.startswith("codemode eval route"))
    assert "toolsets file (+codemode in on)" in route_line
    assert "auxiliary: none outside %s" % ROUTE in route_line
    assert out.index("codemode eval route") < out.index("codemode eval bounds")
