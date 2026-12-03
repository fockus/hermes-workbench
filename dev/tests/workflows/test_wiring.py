"""register(ctx) and the ``workflow`` tool: opt-in, host per call, router model, the run store
(spec workflow-engine Task 16: REQ-004, REQ-005, REQ-012, I-057)."""

import json
import stat
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from wf_contract_harness import RecordingContext, Surface
from wf_contract_run import reap_runners, runner_pids, script
from wf_fakes import FakeApi

from workflows import register
from workflows.wiring import Wiring
from workflows.agents import HermesAgentHost
from workflows.router import ROUTER_MODEL
from workflows.store import RunStore

PLUGIN = Path(__file__).resolve().parents[2] / "workflows"
SMALL = script("await agent('opt-in step', {label: 'one'})\nreturn 'ok'")
TWO = script("const a = await agent('first step', {label: 'a'})\nconst b = await agent('second step', "
             "{label: 'b'})\nreturn {a, b}")
ASKED = "use a workflow to review this"


@pytest.fixture(autouse=True)
def no_runner_left(monkeypatch):
    monkeypatch.setattr("workflows.router.variant_available", lambda alias, provider: alias == "router-codex")
    yield
    reap_runners()


def _classify(route="single-agent"):
    def behave(prompt, kw):
        return ("done", json.dumps({"route": route})) if kw.get("schema") else ("done", "the answer")
    return behave


def _setup(tmp_path, behave=None, settings=None, hosts=None, tag=""):
    """A fake ctx and the real ``register`` over a fake SubagentsAPI; ``hosts`` records each host's cwd."""
    api = FakeApi(tmp_path / ("steps" + tag), behave)
    project = tmp_path / ("project" + tag)
    project.mkdir()
    ctx = RecordingContext(settings, project)

    def make_host(cwd):
        if hosts is not None:
            hosts.append(cwd)
        return HermesAgentHost(api=api.factory, cwd=cwd)

    register(ctx, make_host=make_host)
    return api, ctx, Surface(ctx)


def _call(ctx, args, session="s1"):
    return json.loads(ctx.call_tool("workflow", args, session=session))


def test_register_adds_the_tool_and_the_opt_in_hook_and_starts_nothing(tmp_path, wf_home):
    ctx = RecordingContext(cwd=tmp_path)

    register(ctx)

    tool = ctx.tools["workflow"]
    assert (tool.toolset, set(ctx.tools), set(ctx.hooks)) == ("workflows", {"workflow"},
                                                              {"pre_llm_call", "on_session_open"})
    assert tool.schema["name"] == "workflow" and "explicit" in tool.schema["description"]
    assert set(tool.schema["parameters"]["properties"]) == {"script", "name", "task", "args", "approved"}
    assert runner_pids() == [] and list(wf_home.iterdir()) == []


def test_a_plain_turn_gets_a_one_line_refusal_with_an_estimate_and_no_spawn(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn("what is the capital of France?")

    raw = ctx.call_tool("workflow", {"script": SMALL})

    out = json.loads(raw)
    assert "\n" not in raw.strip() and out["status"] == "refused" and out["tokens"] == 100_000
    assert "tokens" in out["message"] and not api.calls


def test_an_asked_workflow_runs_the_next_ordinary_turn_is_refused_and_cron_is_allowed(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn(ASKED)

    asked = _call(ctx, {"script": SMALL})
    surface.user_turn("thanks, what time is it?")
    later = _call(ctx, {"script": SMALL})
    ctx.cron = SimpleNamespace(job_id="nightly", name="nightly")
    cron = _call(ctx, {"script": SMALL}, session="cron-1")

    assert (asked["status"], later["status"], cron["status"]) == ("done", "refused", "done")
    assert len(api.with_prompt("opt-in step")) == 2


@pytest.mark.parametrize("args", [{}, {"script": SMALL, "name": "chain"}, {"name": "chain", "task": "t"},
                                  {"script": "  "}, {"script": 3}, {"script": SMALL, "task": 3}])
def test_not_exactly_one_of_script_name_or_task_is_a_one_line_error(tmp_path, args):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn(ASKED)

    raw = ctx.call_tool("workflow", args)

    assert "\n" not in raw.strip() and json.loads(raw)["status"] == "error" and not api.calls


def test_a_name_that_is_not_a_workflow_name_is_an_error_not_a_script(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn(ASKED)

    out = _call(ctx, {"name": "two words"})

    assert out["status"] == "error" and not api.calls


def test_a_name_error_never_echoes_the_input(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn(ASKED)

    out = _call(ctx, {"name": "https://user:hunter2@example.com/x"})

    assert out["status"] == "error" and "hunter2" not in json.dumps(out) and not api.calls


def test_a_script_that_is_a_saved_workflows_name_is_refused_not_run(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    folder = tmp_path / "project" / ".claude" / "workflows"
    folder.mkdir(parents=True)
    (folder / "review.js").write_text(SMALL, encoding="utf-8")
    surface.user_turn(ASKED)

    out = _call(ctx, {"script": "review"})

    assert out["status"] == "error" and "name" in out["message"] and not api.calls


def test_resume_builds_its_host_for_the_session_that_asks_not_the_first_one(tmp_path):
    hosts = []
    api, ctx, surface = _setup(tmp_path, hosts=hosts)
    other = tmp_path / "other"
    other.mkdir()
    surface.user_turn(ASKED)
    done = _call(ctx, {"script": TWO})
    folder = RunStore().folder(done["run_id"])
    (folder / "result.json").unlink()
    surface.command("REQ-025", "workflow", "list")  # builds the plugin's controls in the first project
    ctx.cwd = other

    surface.command("REQ-025", "workflow", "resume " + done["run_id"])
    deadline = time.monotonic() + 20
    while not (folder / "result.json").is_file() and time.monotonic() < deadline:
        time.sleep(0.1)

    assert (folder / "result.json").is_file() and hosts[-1] == str(other)


def test_an_exception_inside_the_run_becomes_a_failed_status(tmp_path):
    ctx = RecordingContext(cwd=tmp_path)

    def broken(cwd):
        raise RuntimeError("host exploded")

    register(ctx, make_host=broken)
    Surface(ctx).user_turn(ASKED)

    out = _call(ctx, {"script": SMALL})

    assert out["status"] == "failed" and "host exploded" in out["message"]


def test_the_host_is_built_per_call_with_that_calls_session_cwd(tmp_path):
    hosts = []
    api, ctx, surface = _setup(tmp_path, hosts=hosts)
    other = tmp_path / "other"
    other.mkdir()
    surface.user_turn(ASKED)

    _call(ctx, {"script": SMALL})
    first = list(hosts)  # the run's host, after the one the plugin's controls keep
    ctx.cwd = other
    _call(ctx, {"script": SMALL})

    assert first[-1] == str(tmp_path / "project") and hosts[len(first):] == [str(other)]


def test_a_context_without_cron_support_is_a_plain_user_entry(tmp_path):
    api, ctx, surface = _setup(tmp_path)

    def no_cron():
        raise ImportError("cron.execution_identity")

    ctx.current_cron_execution = no_cron
    surface.user_turn("hello")

    assert _call(ctx, {"script": SMALL})["status"] == "refused"


def test_the_default_host_is_the_hermes_agent_host_of_the_calls_cwd(tmp_path):
    ctx = RecordingContext({"router_model": "  "}, tmp_path)

    host = Wiring(ctx).host()

    # by name: the contract tests reload the workflows package, so a class imported earlier is another object
    assert type(host).__name__ == "HermesAgentHost" and host._cwd == str(tmp_path)
    assert Wiring(ctx).router_model() == ROUTER_MODEL  # a blank setting is no setting


def _loaded_subagents(monkeypatch, api):
    """The subagents plugin as Hermes' loader names it: ``hermes_plugins.subagents``, not importable as ``subagents``."""
    package = types.ModuleType("hermes_plugins.subagents")
    package.__path__ = []
    module = types.ModuleType("hermes_plugins.subagents.api")
    module.SubagentsAPI = lambda cwd=None: api
    package.api = module
    monkeypatch.setitem(sys.modules, "hermes_plugins.subagents", package)
    monkeypatch.setitem(sys.modules, "hermes_plugins.subagents.api", module)
    return package


@pytest.mark.parametrize("managed", [False, True])
def test_the_default_host_spawns_through_the_subagents_plugin_the_loader_imported(tmp_path, monkeypatch, managed):
    api = FakeApi(tmp_path / "steps")
    package = _loaded_subagents(monkeypatch, api)
    ctx = RecordingContext(cwd=tmp_path)
    if managed:  # the real PluginContext: the manager of this profile knows the module
        entry = SimpleNamespace(module=package, enabled=True, manifest=SimpleNamespace(name="subagents"))
        ctx._manager = SimpleNamespace(_plugins={"subagents": entry})
        monkeypatch.delitem(sys.modules, "hermes_plugins.subagents")

    out = Wiring(ctx).host().spawn({"prompt": "classify this", "label": "route"})

    assert out["ok"] is True and [c["prompt"] for c in api.calls] == ["classify this"]


def test_the_router_model_setting_decides_the_classifier_model(tmp_path):
    default_api, ctx, surface = _setup(tmp_path, _classify(), tag="-a")
    set_api, ctx2, surface2 = _setup(tmp_path, _classify(), {"router_model": "haiku"}, tag="-b")
    for ctx_, surface_ in ((ctx, surface), (ctx2, surface2)):
        surface_.user_turn(ASKED)
        _call(ctx_, {"task": "translate this"})

    assert default_api.calls[0]["model"] == "router-codex" and set_api.calls[0]["model"] == "haiku"
    assert default_api.calls[1]["model"] is None  # the chosen route's agent keeps its own


def test_a_script_run_stores_a_private_run_folder_and_a_task_runs_the_route_workflow(tmp_path, wf_home):
    api, ctx, surface = _setup(tmp_path, _classify())
    surface.user_turn(ASKED)

    done = _call(ctx, {"script": TWO, "args": {"x": 1}})
    routed = _call(ctx, {"task": "translate this document"})

    folder = wf_home / "workflows" / "runs" / done["run_id"]
    assert done["status"] == "done" and done["run_id"] in done["text"]
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in folder.iterdir() if p.is_file()} == {0o600}
    assert (folder / "result.json").is_file() and len(api.with_prompt("first step")) == 1
    assert routed["status"] == "done"
    assert "name: 'route'" in (wf_home / "workflows" / "runs" / routed["run_id"] / "script.js").read_text()
    assert any("translate this document" in c["prompt"] and c.get("schema") for c in api.calls)


def test_plugin_yaml_declares_only_the_router_model_setting():
    manifest = yaml.safe_load((PLUGIN / "plugin.yaml").read_text(encoding="utf-8"))

    assert manifest["config_schema"] == {"router_model": {
        "type": "string", "default": ROUTER_MODEL, "description": manifest["config_schema"]["router_model"][
            "description"]}}
    assert "enabled" not in manifest


@pytest.mark.parametrize("message, total", [("use a workflow +500k", 500000), ("use a workflow", None)])
def test_a_budget_directive_in_the_latest_turn_sets_the_runs_budget_total(tmp_path, message, total):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn(message)

    out = _call(ctx, {"script": script("return {total: budget.total}")})

    assert out["status"] == "done" and ('"total": %s' % ("null" if total is None else total)) in out["text"]


def test_a_budget_directive_of_an_earlier_turn_does_not_carry_over(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn("use a workflow +500k")
    surface.user_turn("use a workflow")

    out = _call(ctx, {"script": script("return {total: budget.total}")})

    assert '"total": null' in out["text"]
