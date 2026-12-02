"""Shared fakes and fixtures for the agent API tests (test_api_*.py, Task 12, REQ-031, REQ-032).

Stock delegate_task is the external boundary (replaced by fakes that behave like it at that seam); harness-runner is
a fake module under the ``harnessrunner`` name. Process singletons (limiter, launch ledger, API runs) are fresh per
test: each test module binds the autouse fixtures below."""

import json
import sys
import types

import pytest

BOT = "bot-session"


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch):
    from subagents.limiter import PROCESS_KEY

    monkeypatch.setitem(sys.modules, PROCESS_KEY, types.ModuleType(PROCESS_KEY))


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    """The calling session's workspace (stock session_cwd), never the process's own cwd."""
    import hermes_cli.plugin_session as plugin_session

    folder = tmp_path / "workspace"
    folder.mkdir()
    monkeypatch.setattr(plugin_session, "session_cwd", lambda: str(folder))
    return folder


@pytest.fixture
def registry(hermes, isolated_home, tmp_path):
    from subagents.registry import Registry

    agents = isolated_home / "agents"
    agents.mkdir()
    (agents / "codexer.md").write_text("---\nname: codexer\ndescription: ports code\nmodel: codex:gpt-5.6-sol\n"
                                       "effort: high\n---\nCODEX\n", encoding="utf-8")
    (agents / "reader.md").write_text("---\nname: reader\ndescription: reads\ntools: read_file\n---\nREADER\n",
                                      encoding="utf-8")
    (agents / "checker.md").write_text("---\nname: checker\ndescription: reviews\ntools: Bash, Read, Grep\n"
                                       "model: codex:gpt-5.6-sol\n---\nCHECKER\n", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    return Registry(project, hermes_home=isolated_home, home=isolated_home.parent, skills_root=tmp_path / "no-skills")


class StockLikeDelegate:
    """delegate_task at its seam: routes each task through the given provider, and a background child holds its
    limiter slot (as the launcher's subagent_start counts it) until the test stops it."""

    def __init__(self, monkeypatch, provider=None):
        import tools.delegate_tool as delegate_tool

        self.calls, self.routes, self.provider = [], [], provider
        monkeypatch.setattr(delegate_tool, "delegate_task", self)

    def __call__(self, **kw):
        from subagents.limiter import get_limiter

        self.calls.append(kw)
        if self.provider is not None:
            self.routes += [self.provider.route_task({**task, "index": i}, {}) for i, task in enumerate(kw["tasks"])]
        get_limiter().acquire("child-%d" % len(self.calls), provider=None, wait=False)
        return json.dumps({"status": "dispatched", "delegation_id": "d-%d" % len(self.calls)})


@pytest.fixture
def routed(registry, monkeypatch):
    """The plugin's launcher and provider behind a stock-like delegate_task, inside an agent turn of BOT."""
    import agent.subagent_lifecycle as lifecycle

    from subagents.calls import Calls
    from subagents.enforce import CallerMap
    from subagents.launch import Launcher
    from subagents.limiter import get_limiter
    from subagents.provider import SubagentsProvider

    parent = types.SimpleNamespace(session_id=BOT, _current_turn_id="t1", provider="")
    monkeypatch.setattr(lifecycle, "get_active_subagent_parent", lambda: parent)
    launcher = Launcher(get_limiter(), CallerMap(), Calls())
    provider = SubagentsProvider(registry, admit=launcher.admit,
                                 staged=lambda task: launcher.calls.peek(BOT, "t1", task.get("index"), task))
    return launcher, RoutingStock(monkeypatch, launcher, provider)


def fake_harness(monkeypatch, reply="ported", structured=None, schema_errors=()):
    from harnessrunner.api import StepResult, StepSpec

    steps = []

    class Runner:
        def run_step(self, step):
            steps.append(step)
            return StepResult(reply, step.step_file, "hs-1", step.harness, step.model or "", step.effort, "api",
                              structured, schema_errors, None, None, 0)

    monkeypatch.setitem(sys.modules, "harnessrunner", types.SimpleNamespace(Runner=Runner, StepSpec=StepSpec))
    return steps


SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


class RoutingStock:
    """delegate_task at its seam with the plugin's provider and launcher: each task is routed (a route error answers
    the call as stock does), then its child starts as stock's subagent_start hooks bind it. ``between`` runs after a
    task's route and before its child starts: another caller's spawn landing at that moment."""

    def __init__(self, monkeypatch, launcher, provider):
        import tools.delegate_tool as delegate_tool

        self.launcher, self.provider, self.between, self.children = launcher, provider, [], 0
        monkeypatch.setattr(delegate_tool, "delegate_task", self)

    def __call__(self, **kw):
        from agent.delegation_provider import DelegationRouteError

        task = kw["tasks"][0]
        try:
            self.provider.route_task({**task, "index": 0}, {})
        except DelegationRouteError as exc:
            return json.dumps({"error": str(exc)})
        if self.between:
            self.between.pop(0)()
        self.children += 1
        sid, child = "sa-0-%08x" % self.children, "child-%d" % self.children
        self.launcher.calls.start(BOT, task["goal"], sid, child)
        self.launcher.subagent_start(child_session_id=child, child_subagent_id=sid)
        return json.dumps({"status": "dispatched", "delegation_id": "d-%d" % self.children, "subagent_ids": [sid]})


class SyncStock(RoutingStock):
    """RoutingStock that, like stock, binds each started child to its spawn and returns the child's final answer
    as the call's result, cut by the plugin's Shortener as the live transform_llm_output hook would."""

    def __init__(self, monkeypatch, launcher, provider, answer="done"):
        super().__init__(monkeypatch, launcher, provider)
        self.answer, self.started, self.entered = answer, [], []

    def __call__(self, **kw):
        from agent.delegation_provider import DelegationRouteError

        from subagents.results import Shortener

        self.entered.append(kw)
        if len(self.entered) == 1 and self.between:
            self.between.pop(0)()
        elif len(self.entered) == 2 and self.between:
            self.between.pop(0)()
        task = kw["tasks"][0]
        try:
            self.provider.route_task({**task, "index": 0}, {})
        except DelegationRouteError as exc:
            return json.dumps({"error": str(exc)})
        self.children += 1
        sid, child = "sa-0-%08x" % self.children, "child-%d" % self.children
        slot = self.launcher.calls.start(BOT, task["goal"], sid, child)
        self.started.append(slot)
        self.launcher.subagent_start(child_session_id=child, child_subagent_id=sid)
        spawn = getattr(slot, "spawn", None)
        self.launcher.callers.bind(BOT, child, sid, spawn)
        final = Shortener(self.launcher.callers).transform_llm_output(response_text=self.answer, session_id=child)
        return json.dumps({"results": [{"status": "completed", "summary": final or self.answer, "subagent_id": sid}]})


def sync_routed(registry, monkeypatch, calls=None, answer="done"):
    import agent.subagent_lifecycle as lifecycle

    from subagents.calls import Calls
    from subagents.enforce import CallerMap
    from subagents.launch import Launcher
    from subagents.limiter import get_limiter
    from subagents.provider import SubagentsProvider

    parent = types.SimpleNamespace(session_id=BOT, _current_turn_id="t1", provider="")
    monkeypatch.setattr(lifecycle, "get_active_subagent_parent", lambda: parent)
    launcher = Launcher(get_limiter(), CallerMap(), calls if calls is not None else Calls())
    provider = SubagentsProvider(registry, admit=launcher.admit,
                                 staged=lambda task: launcher.calls.peek(BOT, "t1", task.get("index"), task))
    return launcher, SyncStock(monkeypatch, launcher, provider, answer)


def copied_calls(monkeypatch):
    """calls.py loaded a second time, as another plugin load of the same files has it."""
    import importlib.util

    import subagents.calls as calls_module

    spec = importlib.util.spec_from_file_location("subagents._calls_copy", calls_module.__file__)
    copied = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, copied)
    spec.loader.exec_module(copied)
    return copied
