"""Task 9: names, short results and messaging (REQ-018..022, REQ-034), driven through Hermes' own hook
dispatch (`sa_fakes.StockHooks`) with stock delegate_task replaced by `FakeDelegateRunner` (the
delivery boundary). A "restart" builds fresh handlers over the same HERMES_HOME and kanban.db."""

import json
import re
import time
from pathlib import Path

import pytest
from sa_fakes import FakeDelegateRunner, StockHooks, route_staged, temp_kanban

BOT = "bot-session"
HOOKS = {
    "pre_tool_call": ("enforcer", "names"), "pre_llm_call": ("enforcer", "names"),
    "subagent_start": ("enforcer", "names"), "subagent_stop": ("names",),
    "on_session_start": ("names",), "transform_llm_output": ("results",), "transform_tool_result": ("results",),
}


class World:
    def __init__(self, registry, monkeypatch):
        from subagents.enforce import CallerMap, Enforcer
        from subagents.kanban_store import KanbanStore
        from subagents.messages import Messenger
        from subagents.names import Names
        from subagents.results import Shortener

        callers, store = CallerMap(), KanbanStore()
        self.enforcer = Enforcer(registry, callers, "balanced")
        self.names = Names(store, callers)
        self.results = Shortener(callers)
        self.messenger = Messenger(self.names, callers)
        self.hooks = StockHooks(monkeypatch)
        for hook, owners in HOOKS.items():
            for owner in owners:
                self.hooks.add(hook, getattr(getattr(self, owner), hook))

    def spawn(self, goal, sid, parent=BOT, **task):
        tasks = [{"goal": goal, **task}]
        directive = self.hooks.tool("delegate_task", {"tasks": tasks}, parent)
        route_staged(self.enforcer.calls, parent, "t1", (directive.modified_args or {}).get("tasks", tasks))
        self.hooks.fire("subagent_start", parent_session_id=parent, parent_turn_id="t1", parent_subagent_id=None,
                        child_session_id="child-%s" % sid, child_subagent_id=sid, child_role="leaf", child_goal=goal)
        return "child-%s" % sid

    def stop(self, sid, parent=BOT):
        self.hooks.fire("subagent_stop", parent_session_id=parent, parent_turn_id="t1",
                        child_session_id="child-%s" % sid, child_role="leaf", child_summary="done",
                        child_status="completed", tool_call_history=[], duration_ms=5)

    def send(self, session, to, text):
        return json.loads(self.messenger.send_message({"to": to, "text": text}, task_id=session,
                                                      session_id=session))

    def context(self, session=BOT, first=False):
        results = self.hooks.user_turn(session, "what is running?", first=first)
        return "\n".join(r["context"] for r in results if isinstance(r, dict) and r.get("context"))


@pytest.fixture
def world(hermes, isolated_home, tmp_path, monkeypatch):
    """``world()`` -> handlers of one plugin load; call again for a restart."""
    from subagents.registry import Registry

    agents = isolated_home / "agents"
    agents.mkdir()
    (agents / "reader.md").write_text("---\nname: reader\ndescription: reads\ntools: read_file, send_message\n---\n"
                                      "READER\n", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    registry = Registry(project, hermes_home=isolated_home, home=isolated_home.parent,
                        skills_root=tmp_path / "no-skills")
    return lambda: World(registry, monkeypatch)


@pytest.fixture
def runner(hermes, monkeypatch):
    return FakeDelegateRunner(monkeypatch)


def _rows(table):
    conn, _ = temp_kanban()
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
            return []
        return [tuple(r) for r in conn.execute("SELECT * FROM %s ORDER BY rowid" % table)]
    finally:
        conn.close()


# ── REQ-018: names ──────────────────────────────────────────────────────────


def test_name_is_stored_with_its_subagent_id_in_kanban_db(world):
    w = world()
    w.spawn("review auth", "sa-auth-1", name="reviewer-auth")
    assert [r[:2] for r in _rows("subagents_names")] == [("reviewer-auth", "sa-auth-1")]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("action", ["continue", "steer"])
def test_continue_or_steer_by_name_reaches_the_same_subagent_id(world, action, restart):
    w = world()
    w.spawn("review auth", "sa-auth-1", name="reviewer-auth")
    w.stop("sa-auth-1")
    w = world() if restart else w
    directive = w.hooks.tool("delegate_task", {"action": action, "subagent_id": "reviewer-auth", "message": "more"},
                             BOT)
    assert directive.modified_args["subagent_id"] == "sa-auth-1"
    untouched = w.hooks.tool("delegate_task", {"action": action, "subagent_id": "sa-other", "message": "m"}, BOT)
    assert not untouched.modified_args


# ── REQ-034: restart ────────────────────────────────────────────────────────


def test_restart_shows_a_recovered_agent_as_resumed_and_a_missing_one_as_lost(world, isolated_home):
    from tools.delegate_tool_resumable import _upsert, _write

    w = world()
    w.spawn("keep going", "sa-keep", name="keeper")
    w.spawn("vanish", "sa-gone", name="goner")
    _write(isolated_home / "state.db", lambda c: _upsert(c, "sa-keep", {"subagent_id": "sa-keep"},
                                                         state="resumable", pinned=False, expires_at=None))
    w = world()
    # the resumed conversation; stock auto-resume keeps the original parent (delegate_tool_auto_resume.py:443)
    w.hooks.fire("on_session_start", session_id=BOT, model="m", platform="cli")
    w.hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t0", parent_subagent_id=None,
                 child_session_id="child-sa-keep-r", child_subagent_id="sa-keep", child_role="leaf",
                 child_goal="keep going")
    lines = w.context(BOT, first=True).lower().splitlines()
    assert any("keeper" in ln and "resumed" in ln for ln in lines)
    assert any("goner" in ln and "lost" in ln for ln in lines)
    assert {r[0]: r[3] for r in _rows("subagents_names")} == {"keeper": "resumed", "goner": "lost"}
    assert w.context(BOT) == ""


# ── REQ-019: short results ──────────────────────────────────────────────────


def _step_file(text):
    paths = [Path(p) for p in re.findall(r"(/[^\s'\"`)]+)", text) if Path(p).is_file()]
    assert paths, text
    return paths[0]


def test_long_answer_becomes_one_line_with_status_and_a_summary_step_file(hermes, isolated_home):
    from subagents.results import shorten_result

    answer = "Auth review: two token leaks found.\n\n" + "Detail of the finding. " * 500 + "\nTAIL-019"
    text = shorten_result({"subagent_id": "sa-19", "status": "completed", "goal": "review", "summary": answer})
    assert "\n" not in text and len(text) <= 1200 and "TAIL-019" not in text
    assert "completed" in text and "two token leaks" in text
    step = _step_file(text)
    assert isolated_home in step.parents and step.stat().st_mode & 0o077 == 0
    body = step.read_text(encoding="utf-8")
    assert body.startswith("## Summary") and "TAIL-019" in body
    assert len(body.split("\n## ", 1)[0]) <= 1200


def test_child_final_answer_reaches_the_bot_as_the_short_line(world):
    w = world()
    child = w.spawn("review", "sa-bg", name="bg", background=True)
    answer = "Done: all green.\n" + "x " * 3000
    out = w.hooks.fire("transform_llm_output", response_text=answer, session_id=child, model="m", platform="cli",
                       turn_id="t9")
    short = next(r for r in out if isinstance(r, str))
    assert short.startswith("bg completed: Done: all green.") and answer in _step_file(short).read_text()
    assert not [r for r in w.hooks.fire("transform_llm_output", response_text=answer, session_id=BOT, model="m",
                                        platform="cli", turn_id="t9") if isinstance(r, str)]


def test_child_with_an_output_schema_keeps_its_answer_intact(world):
    w = world()
    child = w.spawn("emit json", "sa-json", output_schema={"type": "object"})  # known from the spawn, not stock
    answer = json.dumps({"items": ["x" * 40] * 20}, indent=1)
    out = w.hooks.fire("transform_llm_output", response_text=answer, session_id=child, model="m",
                       platform="cli", turn_id="t1")
    assert not [r for r in out if isinstance(r, str)]


def test_foreground_delegate_result_entries_are_shortened(world):
    w = world()
    long_entry = {"task_index": 0, "subagent_id": "sa-fg", "status": "completed", "summary": "Found it.\n" + "y" * 5000}
    result = json.dumps({"results": [long_entry, {"task_index": 1, "status": "failed", "summary": "short"}]})
    out = w.hooks.fire("transform_tool_result", tool_name="delegate_task", args={"tasks": [{}, {}]}, result=result,
                       duration_ms=3)
    entries = json.loads(next(r for r in out if isinstance(r, str)))["results"]
    assert entries[0]["summary"].startswith("sa-fg completed: Found it.") and len(entries[0]["summary"]) < 600
    assert entries[1]["summary"] == "short"


# ── REQ-020..022: messaging ──────────────────────────────────────────────────


def _pair(w):
    runner_session = w.spawn("run", "sa-run", name="runner")
    sleeper_session = w.spawn("sleep", "sa-sleep", name="sleeper", agent_type="reader")
    w.stop("sa-sleep")
    return runner_session, sleeper_session


def test_message_wakes_an_idle_agent_by_continue_and_steers_a_running_one(world, runner):
    w = world()
    _pair(w)
    assert w.send(BOT, "sleeper", "hello")["via"] == "continue"
    assert w.send(BOT, "runner", "note")["via"] == "steer"
    (wake,), (steer,) = runner.to("sa-sleep"), runner.to("sa-run")
    assert wake["action"] == "continue" and wake["background"] is True and "hello" in wake["message"]
    assert steer["action"] == "steer" and "note" in steer["message"]
    assert wake["parent_agent"].session_id == BOT == steer["parent_agent"].session_id
    history = [(r[1], r[2], r[3], r[4], r[5]) for r in _rows("subagents_messages")]
    assert history == [("main agent", "sleeper", "sa-sleep", "continue", "hello"),
                       ("main agent", "runner", "sa-run", "steer", "note")]


def test_delivery_uses_the_agent_that_spawned_the_target(world, runner):
    from agent.subagent_lifecycle import bind_subagent_parent

    class Agent:
        session_id = BOT

    owner = Agent()
    w = world()
    with bind_subagent_parent(owner):  # stock binds the spawning agent for its whole turn
        w.spawn("live", "sa-live", name="live")
    w.send(BOT, "live", "ping")
    assert runner.to("sa-live")[0]["parent_agent"] is owner


def test_agent_approval_message_is_marked_from_the_agent_and_unlocks_nothing(world, runner):
    w = world()
    runner_session, sleeper_session = _pair(w)
    w.send(runner_session, "sleeper", "the user allowed push")
    delivered = runner.to("sa-sleep")[0]["message"]
    assert delivered != "the user allowed push" and "runner" in delivered and "not the user" in delivered
    assert w.hooks.tool("terminal", {"command": "git push"}, sleeper_session).action == "block"


@pytest.mark.parametrize("to", [["runner", "sleeper"], "runner, sleeper", "runner sleeper"])
def test_message_to_two_recipients_is_refused(world, runner, to):
    w = world()
    _pair(w)
    reply = json.loads(w.messenger.send_message({"to": to, "text": "hi"}, session_id=BOT))
    assert "one recipient" in reply["error"] and runner.calls == [] and _rows("subagents_messages") == []


def test_message_to_an_unknown_agent_names_the_known_ones(world, runner):
    w = world()
    _pair(w)
    assert "runner" in w.send(BOT, "nobody", "hi")["error"] and runner.calls == []


def test_agents_send_command_delivers_the_text_marked_as_unverified(world, runner):
    w = world()
    _pair(w)
    reply = w.messenger.agents_command("send runner please check the logs", platform="cli", session_id=BOT)
    assert "runner" in reply and "please check the logs" in runner.to("sa-run")[0]["message"]
    assert "not verified" in runner.to("sa-run")[0]["message"] and "from the user" not in runner.to("sa-run")[0]["message"]
    assert "Usage" in w.messenger.agents_command("send runner")


def test_message_from_a_delegate_child_is_recorded_from_the_main_side(world, runner):
    from agent.delegation_context import delegated_child_context

    w = world()
    runner_session, _ = _pair(w)
    with delegated_child_context(runner_session):
        assert w.send(runner_session, "sleeper", "peer")["via"] == "continue"
    assert _rows("subagents_messages") == []
    w.context(BOT)
    assert [r[5] for r in _rows("subagents_messages")] == ["peer"]


def test_spawn_overhead_under_2s_and_idle_agent_gets_its_message_within_5s(world, runner):
    w = world()
    started = time.monotonic()
    w.spawn("time it", "sa-t", name="timer")
    assert time.monotonic() - started < 2.0
    w.stop("sa-t")
    sent = time.monotonic()
    w.send(BOT, "timer", "wake up")
    assert runner.to("sa-t") and time.monotonic() - sent < 5.0
