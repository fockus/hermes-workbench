"""Harness models pass through SubagentsAPI and the pattern router picks its classifier model
(spec workflow-engine Task 14: REQ-012, REQ-032, AGR-059)."""

import json
import sys
import types
from pathlib import Path

import pytest
from wf_fakes import FakeApi, ScriptedHost

from workflows import router
from workflows.agents import HermesAgentHost
from workflows.engine import WorkflowEngine
from workflows.router import ROUTER_MODEL, RouterHost, route_request

PLUGIN = Path(__file__).resolve().parents[2] / "workflows"


def _classifier(label="route", **kw):
    return {"agentId": "wf-run/wf-agent-1", "prompt": "pick", "label": label, **kw}


def test_the_classifier_spawn_gets_the_router_model_and_other_spawns_keep_theirs():
    inner = ScriptedHost()
    host = RouterHost(inner, "gpt-6-luna")

    host.spawn(_classifier())
    host.spawn(_classifier("single-agent"))
    host.spawn(_classifier("worker", model="haiku"))

    models = [req.get("model") for req in inner.spawns]
    assert models == ["gpt-6-luna", None, "haiku"]


def test_an_explicit_model_on_the_classifier_request_is_not_overridden():
    inner = ScriptedHost()

    RouterHost(inner, "gpt-6-luna").spawn(_classifier(model="opus"))

    assert inner.spawns[0]["model"] == "opus"


def test_the_router_model_defaults_to_the_router_alias_and_its_first_available_variant():
    inner = ScriptedHost()

    RouterHost(inner, available=lambda alias, provider: True).spawn(_classifier())

    assert ROUTER_MODEL == "router" and inner.spawns[0]["model"] == "router-codex"


def test_gate_load_abort_and_resume_reach_the_inner_host():
    inner = ScriptedHost(scripts={"x": "return 1"})
    host = RouterHost(inner, "gpt-6-luna")

    gate = host.gate("true", "/work")
    loaded = host.load({"name": "x"})
    aborted = host.abort("wf-run/wf-agent-3")
    resumed = host.resume("wf-run/wf-agent-3", "go on")

    assert gate == {"ok": True, "output": ""} and loaded == {"ok": True, "script": "return 1"}
    assert aborted is None and inner.aborts == ["wf-run/wf-agent-3"] and inner.loads == [{"name": "x"}]
    assert resumed == {"ok": True, "text": "resumed wf-run/wf-agent-3"}


def test_route_request_carries_the_task_and_only_the_given_optional_keys():
    bare = route_request("translate it", None)
    some = route_request("fix it", {"max_iterations": 3, "threshold": 0.9, "other": 1, "gate": None})
    full = route_request("t", {"max_iterations": 2, "threshold": 0.5, "criteria": "tidy", "gate": "make test"})

    assert bare == {"name": "route", "args": {"task": "translate it"}}
    assert some == {"name": "route", "args": {"task": "fix it", "max_iterations": 3, "threshold": 0.9}}
    assert full["args"] == {"task": "t", "max_iterations": 2, "threshold": 0.5, "criteria": "tidy",
                            "gate": "make test"}


@pytest.mark.parametrize("model", ["claude-code:haiku", "codex:gpt-6-luna", "pi:sonnet"])
def test_a_harness_model_reaches_the_subagents_api_untouched(tmp_path, monkeypatch, model):
    monkeypatch.setitem(sys.modules, "harnessrunner", types.ModuleType("harnessrunner"))
    api = FakeApi(tmp_path / "steps")
    host = RouterHost(HermesAgentHost(api=api.factory), "gpt-6-luna")

    result = host.spawn({"agentId": "wf-run/wf-agent-1", "prompt": "review", "label": "rev", "model": model})

    assert result["ok"] is True and [c["model"] for c in api.calls] == [model]
    assert not (PLUGIN / "harness.py").exists()  # Task 14 is a pass-through, not a harness module


def test_router_module_stays_small():
    assert len(Path(router.__file__).read_text(encoding="utf-8").splitlines()) <= 120


def test_route_workflow_classifies_on_the_router_variant_and_runs_the_chosen_agent_on_its_default_model(tmp_path):
    engine = WorkflowEngine(host=None)
    if not engine.available():
        pytest.skip("node is not available")
    pytest.importorskip("tools.delegation_output_schema")

    def behave(prompt, kw):
        if kw.get("schema"):
            return "done", json.dumps({"route": "single-agent", "reason": "one agent is enough"})
        return "done", "the translation"

    api = FakeApi(tmp_path / "steps", behave)
    host = RouterHost(HermesAgentHost(api=api.factory, cwd=str(tmp_path)), available=lambda a, p: a == "router-claude")

    summary = WorkflowEngine(host=host).run(
        (PLUGIN / "templates" / "route.js").read_text(encoding="utf-8"), {"task": "translate this"}, None,
        entry="user", approved=True)

    assert summary.status == "done", summary.text
    classifier, worker = api.calls
    assert classifier["model"] == "router-claude" and classifier["schema"]
    assert worker["model"] is None and "translate this" in worker["prompt"]
    assert "the translation" in summary.text
