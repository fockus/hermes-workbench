"""A bare WorkflowEngine (no host) works in the folder the user is in, and its CLI entry finds saved workflows
(AGR-101: REQ-028, REQ-016)."""

import importlib
import sys
import types

import pytest
from wf_contract_run import script
from wf_fakes import FakeApi, ScriptedHost

from workflows.engine import WorkflowEngine

pytestmark = pytest.mark.skipif(not WorkflowEngine().available(), reason="needs Node and runner/main.mjs")


def _agents():
    """The module the engine imports at call time (other tests reload it, so no top-level import)."""
    return importlib.import_module("workflows.agents")


def _saved(folder, name, marker):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (name + ".js")).write_text(script("await agent('%s', {label: 'x'})" % marker), encoding="utf-8")


def test_bare_engine_host_carries_the_session_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(_agents(), "_session_cwd", lambda: str(tmp_path / "session"))
    monkeypatch.chdir(tmp_path)

    host = WorkflowEngine()._agent_host()

    assert host._cwd == str(tmp_path / "session")


def test_bare_engine_host_falls_back_to_the_process_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(_agents(), "_session_cwd", lambda: "")
    monkeypatch.chdir(tmp_path)

    host = WorkflowEngine()._agent_host()

    assert host.gate("echo ok")["ok"] is True
    assert host.load({"name": "nothing"})["message"] == "no saved workflow named nothing"


def test_an_engine_given_a_host_builds_no_default(monkeypatch):
    monkeypatch.setattr(_agents(), "HermesAgentHost", lambda **kw: pytest.fail("a default host was built"))
    given = ScriptedHost()

    assert WorkflowEngine(host=given)._agent_host() is given


def test_cli_entry_finds_a_project_workflow_in_saved_dirs_order(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setattr(_agents(), "_session_cwd", lambda: "")
    _saved(project / ".claude" / "workflows", "pick", "from:claude")
    _saved(project / ".agents" / "workflows", "pick", "from:agents")
    host = ScriptedHost()

    summary = WorkflowEngine(host=host).run("pick", entry="cli")

    assert summary.status == "done" and [s["prompt"] for s in host.spawns] == ["from:agents"]


def test_user_entry_does_not_look_in_the_process_folder_and_fails_with_the_hosts_message(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _saved(tmp_path / ".hermes" / "workflows", "pick", "from:project")
    host = ScriptedHost()

    summary = WorkflowEngine(host=host).run("pick", entry="user")

    assert summary.status == "failed" and "no workflow pick" in summary.text and host.spawns == []


def test_cli_entry_with_an_unknown_name_fails_with_the_lookup_message(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    summary = WorkflowEngine(host=ScriptedHost()).run("nothing-here", entry="cli")

    assert summary.status == "failed" and "no saved workflow named nothing-here" in summary.text


def test_cli_entry_keeps_what_the_host_loaded(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _saved(tmp_path / ".hermes" / "workflows", "pick", "from:project")
    host = ScriptedHost(scripts={"pick": script("await agent('from:host', {label: 'x'})")})

    WorkflowEngine(host=host).run("pick", entry="cli")

    assert [s["prompt"] for s in host.spawns] == ["from:host"]


def test_a_bare_engine_agent_gate_failure_is_the_agents_error(tmp_path, monkeypatch):
    api = FakeApi(tmp_path / "steps")
    fake = types.ModuleType("subagents.api")
    fake.SubagentsAPI = lambda cwd=None: api
    package = types.ModuleType("subagents")
    package.__path__, package.api = [], fake
    monkeypatch.setitem(sys.modules, "subagents", package)
    monkeypatch.setitem(sys.modules, "subagents.api", fake)
    monkeypatch.setattr(_agents(), "_session_cwd", lambda: "")
    monkeypatch.chdir(tmp_path)
    body = "const bad = await agent('fix it', {label: 'gated', gate: \"sh -c 'echo GATE-OUT-42; exit 3'\"})\n" \
           "return {gated_null: bad === null}"

    summary = WorkflowEngine().run(script(body), entry="user", approved=True)

    assert "GATE-OUT-42" in summary.text and "no workspace" not in summary.text


def test_cli_entry_without_the_agents_module_looks_in_the_process_folder(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "workflows.agents", None)
    monkeypatch.chdir(tmp_path)
    _saved(tmp_path / ".hermes" / "workflows", "pick", "from:project")
    host = ScriptedHost()

    summary = WorkflowEngine(host=host).run("pick", entry="cli")

    assert summary.status == "done" and [s["prompt"] for s in host.spawns] == ["from:project"]
