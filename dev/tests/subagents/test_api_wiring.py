"""SubagentsAPI over the registered plugin (SA2-WIRE stage 2; REQ-031, I-034, I-050): an API spawn goes through the
plugin's pre_tool_call chain like a model's call, a background run settles at its child's subagent_stop, a queued run
is promoted through Launcher.promote, and other plugins can stop and resume an agent."""

import json
import re
import sys
import types
from pathlib import Path

import pytest
from sa_fakes import FakeContext, parent_turn

BOT = "bot-session"


class Stock:
    """delegate_task at its seam behind the registered plugin: a spawn routes each task through the registered
    provider and fires every subagent_start hook as stock does (tools/delegate_tool.py:377-384); control calls are
    recorded and answered as stock answers them."""

    def __init__(self, ctx, monkeypatch, answer="resumed answer"):
        import tools.delegate_tool as delegate_tool

        self.ctx, self.answer, self.spawns, self.controls, self.children = ctx, answer, [], [], 0
        monkeypatch.setattr(delegate_tool, "delegate_task", self)

    def __call__(self, **kw):
        from agent.delegation_provider import DelegationRouteError

        if kw.get("action"):
            self.controls.append(kw)
            if kw["action"] == "continue":
                return json.dumps({"results": [{"status": "completed", "summary": self.answer,
                                                "subagent_id": kw["subagent_id"]}]})
            return json.dumps({"action": kw["action"], "subagent_id": kw["subagent_id"], "status": "ok"})
        self.spawns.append(kw)
        task = kw["tasks"][0]
        try:
            self.ctx.providers[0].route_task({**task, "index": 0}, {})
        except DelegationRouteError as exc:
            return json.dumps({"error": str(exc)})
        self.children += 1
        sid, child = "sa-0-%08x" % self.children, "child-%d" % self.children
        self.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t1", parent_subagent_id=None,
                  child_session_id=child, child_subagent_id=sid, child_role="leaf", child_goal=task["goal"])
        return json.dumps({"status": "dispatched", "delegation_id": "d-%d" % self.children, "subagent_ids": [sid]})

    def fire(self, hook, **payload):
        return [cb(**payload) for cb in self.ctx.hooks.get(hook, [])]

    def stop(self, child, status="completed", summary="all read"):
        self.fire("subagent_stop", parent_session_id=BOT, parent_turn_id="t1", child_session_id=child,
                  child_role="leaf", child_summary=summary, child_status=status, tool_call_history=[], duration_ms=5)


@pytest.fixture
def plugin(hermes, isolated_home, monkeypatch):
    """The registered plugin (fresh process singletons) behind a stock-like delegate_task; a typed agent `reader`."""
    import subagents
    from subagents.limiter import PROCESS_KEY

    monkeypatch.setitem(sys.modules, PROCESS_KEY, types.ModuleType(PROCESS_KEY))
    agents = isolated_home / "agents"
    agents.mkdir()
    (agents / "reader.md").write_text("---\nname: reader\ndescription: reads\n---\nREADER BODY\n", encoding="utf-8")
    ctx = FakeContext()
    subagents.register(ctx)
    return types.SimpleNamespace(ctx=ctx, stock=Stock(ctx, monkeypatch))


def _parts():
    from hermes_constants import get_hermes_home

    from subagents.limiter import process_shared

    return process_shared("api_parts", dict)[str(get_hermes_home())]


def _api():
    from subagents.api import SubagentsAPI

    return SubagentsAPI()


def test_api_spawn_carries_the_definition_body_and_its_name_answers_send(plugin):
    with parent_turn(BOT):
        result = _api().spawn("reader", "read the notes", name="rita", background=True)
        _api().send("rita", "also the README", "workflow")

    assert result.status == "running", result.line
    assert "READER BODY" in plugin.stock.spawns[0]["tasks"][0]["context"]
    steer = plugin.stock.controls[-1]
    assert (steer["action"], steer["subagent_id"]) == ("steer", result.subagent_id)


def test_background_api_run_is_done_at_its_childs_stop_and_a_foreign_stop_changes_nothing(plugin):
    with parent_turn(BOT):
        result = _api().spawn("reader", "read the notes", background=True)

    plugin.stock.stop("someone-else", summary="not mine")
    assert _api().status()[0]["status"] == "running"

    plugin.stock.stop("child-1", summary="all read: 3 notes")
    run = _api().status()[0]
    assert (run["status"], run["subagent_id"]) == ("done", result.subagent_id)
    assert "all read: 3 notes" in run["line"]
    assert Path(run["step_file"]).read_text(encoding="utf-8").startswith("## Summary")


def test_a_queued_api_run_is_promoted_through_launcher_promote(plugin):
    from subagents.limiter import get_limiter

    for i in range(get_limiter().max_running):
        get_limiter().acquire("busy-%d" % i, provider=None, wait=False)
    with parent_turn(BOT):
        queued = _api().spawn("reader", "read later", background=True)
    assert queued.status == "queued", queued.line

    _parts().launcher.promote(get_limiter().release("busy-0"))

    assert _api().status()[0]["status"] == "promoted"
    source = (Path(__file__).parents[2] / "subagents" / "api.py").read_text(encoding="utf-8")
    assert not re.search(r"\._start\(", source)


def test_stop_ends_an_agent_through_stock_stop(plugin):
    with parent_turn(BOT):
        started = _api().spawn("reader", "read the notes", background=True)
        _api().stop(started.subagent_id)

    stop = plugin.stock.controls[-1]
    assert (stop["action"], stop["subagent_id"]) == ("stop", started.subagent_id)
    assert stop["parent_agent"].session_id == BOT


def test_resume_continues_an_agent_and_returns_its_answer(plugin):
    with parent_turn(BOT):
        started = _api().spawn("reader", "read the notes", background=True)
        plugin.stock.stop("child-1")
        resumed = _api().resume(started.subagent_id, "and now the README", "workflow")

    call = plugin.stock.controls[-1]
    assert (call["action"], call["subagent_id"], call["background"]) == ("continue", started.subagent_id, False)
    assert "workflow" in call["message"] and "not user approval" in call["message"]
    assert resumed.status == "done" and "resumed answer" in resumed.line
    assert resumed.step_file.read_text(encoding="utf-8").startswith("## Summary")


def test_a_cwd_outside_the_workspace_or_not_a_folder_is_refused_before_any_child(plugin, tmp_path):
    from subagents.api import SubagentsAPI

    ws = tmp_path / "ws"
    (ws / "notes.md").parent.mkdir()
    (ws / "notes.md").write_text("x", encoding="utf-8")
    api = SubagentsAPI(cwd=lambda: str(ws))
    with parent_turn(BOT):
        outside = api.spawn("reader", "read", cwd=str(tmp_path))
        missing = api.spawn("reader", "read", cwd=str(ws / "gone"))
        a_file = api.spawn("reader", "read", cwd="notes.md")

    assert outside.status == "failed" and "outside the session workspace" in outside.line
    assert missing.status == "failed" and "not an existing folder" in missing.line
    assert a_file.status == "failed" and "not an existing folder" in a_file.line
    assert plugin.stock.spawns == []


def test_a_hermes_child_runs_only_in_the_session_workspace_until_req_027(plugin, tmp_path):
    from subagents.api import SubagentsAPI

    (tmp_path / "ws" / "sub").mkdir(parents=True)
    api = SubagentsAPI(cwd=lambda: str(tmp_path / "ws"))
    with parent_turn(BOT):
        sub = api.spawn("reader", "read", cwd="sub")
        own = api.spawn("reader", "read", cwd=str(tmp_path / "ws"), background=True)

    assert sub.status == "failed" and "REQ-027" in sub.line  # refused, never silently run in the workspace
    # stock seeds the child's cwd from the parent's terminal record, which may be another repo: refused too
    assert own.status == "failed" and "REQ-027" in own.line
    assert plugin.stock.spawns == []


def test_a_harness_child_with_cwd_runs_in_that_sub_folder(plugin, monkeypatch, tmp_path):
    from sa_api_fakes import fake_harness

    from subagents.api import SubagentsAPI

    (tmp_path / "ws" / "sub").mkdir(parents=True)
    steps = fake_harness(monkeypatch)
    result = SubagentsAPI(cwd=lambda: str(tmp_path / "ws")).spawn("reader", "port it", model="codex:gpt-5.6-sol",
                                                                    cwd="sub")

    assert result.status == "done", result.line
    assert steps[0].cwd == (tmp_path / "ws" / "sub").resolve()


def test_a_child_that_may_not_delegate_is_refused_a_harness_spawn_too(plugin, monkeypatch, isolated_home, tmp_path):
    from sa_api_fakes import fake_harness

    from subagents.api import SubagentsAPI

    (isolated_home / "agents" / "leafy.md").write_text("---\nname: leafy\ndescription: reads only\ntools: Read\n---\n"
                                                      "LEAF\n", encoding="utf-8")
    steps = fake_harness(monkeypatch)
    with parent_turn(BOT):
        _api().spawn("leafy", "read the notes", background=True)
    with parent_turn("child-1"):
        hermes = _api().spawn("reader", "port it")
        harness = SubagentsAPI(cwd=lambda: str(tmp_path)).spawn("reader", "port it", model="codex:gpt-5.6-sol")

    assert hermes.status == "failed" and "may not call delegate_task" in hermes.line
    assert harness.status == "failed" and "may not call delegate_task" in harness.line
    assert steps == [] and len(plugin.stock.spawns) == 1


def test_a_background_run_with_a_schema_fails_at_a_stop_whose_answer_does_not_match(plugin):
    from sa_api_fakes import SCHEMA

    with parent_turn(BOT):
        _api().spawn("reader", "check it", background=True, schema=SCHEMA)
        _api().spawn("reader", "check it", background=True, schema=SCHEMA)

    plugin.stock.stop("child-1", summary="all fine, no JSON here")
    plugin.stock.stop("child-2", summary='{"ok": true}')
    runs = _api().status()
    assert runs[0]["status"] == "failed" and "schema errors" in runs[0]["line"]
    assert runs[1]["status"] == "done", runs[1]["line"]


def test_resume_with_a_schema_fails_on_an_answer_that_does_not_match(plugin):
    from sa_api_fakes import SCHEMA

    with parent_turn(BOT):
        started = _api().spawn("reader", "read the notes", background=True)
        plugin.stock.stop("child-1")
        resumed = _api().resume(started.subagent_id, "answer as JSON", "workflow", schema=SCHEMA)

    assert resumed.status == "failed" and "schema errors" in resumed.line


def test_a_stop_landing_while_a_run_turns_running_still_settles_it(plugin):
    import threading

    api = _api()
    run = {"id": "api-race", "agent_type": "reader", "name": None, "prompt": "p", "root_task": None, "model": None,
           "effort": None, "background": True, "status": "queued", "line": "", "subagent_id": None,
           "step_file": None, "lease": None}
    inner = threading.Lock()

    class StopInTheGap:
        """The runs lock; the child's stop lands right after the first release that published the child's id."""

        fired = False

        def __enter__(self):
            inner.acquire()

        def __exit__(self, *exc):
            inner.release()
            if run["subagent_id"] and not StopInTheGap.fired:
                StopInTheGap.fired = True
                api._settle("sa-race", "completed", "fast answer")

    api._runs.lock = StopInTheGap()
    api._runs.items.append(run)
    api._running(run, "sa-race", "started")

    assert run["status"] == "done", run["line"]


def test_a_background_runs_schema_cannot_be_loosened_after_spawn(plugin):
    import copy

    from sa_api_fakes import SCHEMA

    mine = copy.deepcopy(SCHEMA)
    with parent_turn(BOT):
        _api().spawn("reader", "check it", background=True, schema=mine)
    mine["required"].clear()
    _api().status()[0]["schema"]["required"].clear()

    plugin.stock.stop("child-1", summary="{}")
    assert _api().status()[0]["status"] == "failed"


def test_resume_with_an_invalid_schema_fails_before_any_continue(plugin):
    plugin.stock.answer = "{}"
    with parent_turn(BOT):
        started = _api().spawn("reader", "read the notes", background=True)
        plugin.stock.stop("child-1")
        resumed = _api().resume(started.subagent_id, "answer as JSON", "workflow", schema={"type": "objekt"})

    assert resumed.status == "failed" and "not a valid JSON Schema" in resumed.line
    assert [c["action"] for c in plugin.stock.controls] == []
    assert _api().status()[-1]["status"] == "failed"
