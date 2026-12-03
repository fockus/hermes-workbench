"""Phase 1 integration (spec Task 14, scenarios 1-7): the real plugin wiring inside an in-process Hermes
(real PluginContext and PluginManager, stock hook dispatch, stock routing registry, stock kanban.db).
External boundaries replaced: stock delegate_task (the delivery/launch call), the turn's active parent
agent, code-mode's tool-list hook and the CLI host that receives injected messages."""

import json
import logging
import re
import sys
import types
from pathlib import Path

import pytest
import yaml
from sa_fakes import FakeDelegateRunner
from sa_phase1 import CFG, Hermes, drop_plugin_modules, kanban_rows, write_agent, write_config, write_console

EDIT = {"path": "README.md", "content": "x"}
RENDER = "import sys\nprint(open(sys.argv[1], encoding='utf-8').read())\n"


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return path


@pytest.fixture
def boot(monkeypatch, isolated_home, project, hermes):
    """``boot(settings, delegation)``: a fresh Hermes process with the plugin loaded."""
    drop_plugin_modules()

    def make(settings=None, delegation=CFG):
        write_config(isolated_home, settings, delegation)
        return Hermes(monkeypatch, project)

    return make


def test_REQ_001__one_delegation_path_and_safe_degradation(boot, monkeypatch, isolated_home, caplog):
    import tools.delegate_tool as delegate_tool
    from tools.delegate_tool_routes import schema_extension
    from tools.registry import registry

    h = boot()
    params, _ = schema_extension(CFG)
    assert {"agent_type", "name"} <= set(params)
    assert set(h.plugin_tools()) == {"send_message"}
    delegation = [n for n in registry._merged_tools(h.scope) if re.search("delegat|spawn|subagent", n, re.I)]
    assert delegation == ["delegate_task"]

    other_home = isolated_home.parent / "copy-after-update"
    other_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other_home))

    def updated_delegate_task(goal=None, context=None, tasks=None, role=None, background=None, output_schema=None,
                              action=None, message=None, parent_agent=None):
        return "{}"

    monkeypatch.setattr(delegate_tool, "delegate_task", updated_delegate_task)
    drop_plugin_modules()
    with caplog.at_level(logging.WARNING):
        copy = boot()
    assert copy.hooks() == {} and copy.plugin_tools() == {}
    assert "delegate_task.subagent_id" in caplog.text and "stock delegate_task keeps working" in caplog.text
    assert schema_extension(CFG) == ({}, "")
    assert registry.get_entry("delegate_task", scope=copy.scope) is not None


def test_REQ_002__orchestrator_bot_with_the_console(boot, isolated_home, project):
    soul = isolated_home / "SOUL.md"
    soul.write_text("# My soul\nBe kind to the user.\n", encoding="utf-8")
    write_console(project, "# Console CONSOLE-HEAD\n- track A: running\n")
    h = boot({"orchestrator_mode": "balanced"})

    h.fire("on_session_start", session_id="main", platform="cli")
    text = soul.read_text(encoding="utf-8")
    assert "Be kind to the user." in text and text.count("<!-- orchestrator:start -->") == 1
    first = h.turn("main", "what does the README say?", first=True)
    assert first.startswith("Orchestrator console") and "CONSOLE-HEAD" in first
    reads = [h.tool("read_file", {"path": "README.md"}, "main").action for _ in range(4)]
    assert reads == [None, None, None, "block"]

    h.turn("main", "fix the README typo", turn="t2")
    own = h.tool("write_file", EDIT, "main", "t2")
    assert own.action == "block" and "delegate_task" in own.message
    assert h.spawn("main", "fix the README typo", "sa-typo", turn="t2").blocked is None
    h.stop("main", "sa-typo")

    h.turn("main", "do it yourself", turn="t3")
    assert h.tool("write_file", EDIT, "main", "t3").action is None
    h.turn("main", "thanks", turn="t4")
    assert h.tool("write_file", EDIT, "main", "t4").action == "block"

    for n in (1, 2):
        h.spawn("main", "job %d" % n, "sa-job%d" % n, turn="t4")
        h.stop("main", "sa-job%d" % n)
    reminders = [ln for ln in h.turn("main", "status?", turn="t5").splitlines() if ln.startswith("Reminder")]
    assert len(reminders) == 1 and "update the console" in reminders[0]
    assert "Reminder" not in h.turn("main", "and now?", turn="t6")

    h.fire("post_compaction", session_id="main", old_session_id="main", platform="cli")
    assert h.turn("main", "after the compaction", turn="t7").startswith("Orchestrator console")


def test_REQ_008__typed_agents_from_trusted_sources(boot, isolated_home, project, caplog):
    from agent.delegation_provider import DelegationRouteError

    home = isolated_home.parent
    write_agent(home / ".claude" / "agents", "mb-reviewer", "REVIEWER-HOME-BODY", colour="blue")
    skills = home / ".claude" / "skills" / "memory-bank"
    write_agent(skills / "agents", "mb-reviewer", "REVIEWER-BANK-BODY")
    write_agent(skills / "agents", "mb-planner", "PLANNER-BANK-BODY")
    (skills / "scripts").mkdir(parents=True)
    (skills / "scripts" / "mb-agent-render.py").write_text(RENDER, encoding="utf-8")
    write_agent(home / ".claude" / "agents", "critic", "CRITIC-BROAD-BODY")
    malformed = project / ".claude" / "agents" / "critic.md"
    malformed.parent.mkdir(parents=True, exist_ok=True)
    malformed.write_text("---\nname: critic\ntools: Read\nthe closing line is missing\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        h = boot()
        reviewer = h.spawn("main", "review auth", None, agent_type="mb-reviewer", context="CALLER-CONTEXT")
        planner = h.spawn("main", "plan", None, agent_type="mb-planner")
        with pytest.raises(DelegationRouteError, match="critic"):
            h.spawn("main", "criticise", None, agent_type="critic")
        with pytest.raises(DelegationRouteError, match="mb-reviewer"):
            h.spawn("main", "review", None, agent_type="mb-reviwer")

    assert "REVIEWER-HOME-BODY" in reviewer.task["context"] and "CALLER-CONTEXT" in reviewer.task["context"]
    assert "REVIEWER-BANK-BODY" not in reviewer.task["context"]
    assert "PLANNER-BANK-BODY" in planner.task["context"]
    assert "colour" in caplog.text
    assert str(malformed) in caplog.text and "refusing agent type critic" in caplog.text


def test_REQ_012__model_and_tools_per_agent(boot, isolated_home, monkeypatch):
    filters = []
    codemode = types.ModuleType("codemode")
    codemode.register_tool_filter = filters.append
    monkeypatch.setitem(sys.modules, "codemode", codemode)
    write_agent(isolated_home / "agents", "opusy", "OPUS-BODY", model="opus", effort="high", tools=["Read", "Grep"])
    h = boot({"orchestrator_mode": "balanced"})

    typed = h.spawn("main", "deep review", "sa-opus", agent_type="opusy")
    tiered = h.spawn("main", "quick fix", "sa-tier", effort="medium")

    assert (typed.route["provider"], typed.route["model"], typed.route["reasoning_effort"]) == (
        "claude-subscription-directsdk", "opus", "high")
    assert "OPUS-BODY" in typed.task["context"]
    assert tiered.route["reasoning_effort"] == "medium"
    assert h.tool("terminal", {"command": "ls"}, typed.session).action == "block"
    assert h.tool("read_file", {"path": "a"}, typed.session).action is None
    h.turn("main", "check the edit tools")
    assert h.tool("write_file", EDIT, "main").action == "block"
    assert h.tool("write_file", EDIT, tiered.session).action is None

    names = ["read_file", "search_files", "terminal", "write_file", "delegate_task"]

    def visible(session):
        tools = [{"type": "function", "function": {"name": n}} for n in names]
        for fn in filters:
            tools = fn(session_id=session, tools=tools)
        return [t["function"]["name"] for t in tools]

    assert visible(typed.session) == ["read_file", "search_files"]
    assert visible("main") == names and visible(tiered.session) == names


def test_REQ_015__depth_and_the_global_limiter(boot, isolated_home, monkeypatch, tmp_path):
    from sa_stock import Main, delegate

    agents = isolated_home / "agents"
    write_agent(agents, "leafy", "LEAF", tools=["Read"])
    write_agent(agents, "boss", "BOSS", tools=["Read", "Task"])
    providers = {"w-opus": "claude-subscription-directsdk", "w-gpt": "openai-codex", "w-kimi": "opencode-go"}
    for kind in providers:
        write_agent(agents, kind, "WORKER", model=kind[2:])
    h = boot(delegation=None)
    config = isolated_home / "config.yaml"

    report = h.cli_command(["doctor"])
    assert "delegation.backend: subagents needed" in report and "delegation.max_spawn_depth: 5 needed" in report
    original = config.read_bytes()
    h.cli_command(["setup"], answer="n\nn\n")
    assert config.read_bytes() == original
    h.cli_command(["setup"], answer="y\nn\n")
    delegation = yaml.safe_load(config.read_text(encoding="utf-8"))["delegation"]
    assert delegation["backend"] == "subagents" and delegation["max_spawn_depth"] == 5

    assert h.spawn("main", "plan", None, agent_type="leafy", role="orchestrator").task["role"] == "leaf"
    assert h.spawn("main", "plan", None, agent_type="boss", role="orchestrator").task["role"] == "orchestrator"

    parents = {s: Main(s, tmp_path / ("%s.db" % s)) for s in ("child-sub", "workflow", "team")}
    running, owner, ran = {}, {}, set()

    def track(parent, sid, kind):
        running[sid], owner[sid] = providers[kind], parent
        ran.add(sid)
        per = [list(running.values()).count(p) for p in providers.values()]
        assert len(running) <= 8 and max(per) <= 4, (len(running), per)

    queued = []
    for i in range(30):
        parent, kind = list(parents)[i // 10], list(providers)[i % 3]
        goal = "job%d@%s" % (i, parent)
        out = delegate(h, monkeypatch, parents[parent], {"tasks": [{"goal": goal, "agent_type": kind}]})
        if out.sessions:
            track(parent, out.sessions[0], kind)
        else:
            assert json.loads(out.result)["status"] == "queued"
            queued.append(goal)
    assert len(running) == 8 and len(queued) == 22
    assert len(kanban_rows("queue")) == 22

    while running:
        session = next(iter(running))
        del running[session]
        h.fire("subagent_stop", parent_session_id=owner[session], parent_turn_id="t1", child_session_id=session,
               child_role="leaf", child_summary="done", child_status="completed", tool_call_history=[], duration_ms=5)
    told = "\n".join(h.cli.injected())  # round 2 (launch.py:264): never relaunched; each requester is told
    assert len(ran) == 8 and kanban_rows("queue") == [] and all(goal in told for goal in queued)

    from subagents.limiter import get_limiter

    for n in range(1000):  # the root task's earlier agents, each finished
        assert get_limiter().acquire("big-%d" % n, provider="x", root_task="root-big") == "running"
        get_limiter().release("big-%d" % n)
    big = delegate(h, monkeypatch, Main("root-big", tmp_path / "big.db"), {"tasks": [{"goal": "big 1000"}]})
    assert big.sessions == [] and "limit of 1000 agents" in big.result


def test_REQ_018__background_agents_with_names_and_short_results(boot, isolated_home, project):
    from tools.delegate_tool_resumable import _upsert, _write

    write_console(project, "# Console\n")
    h = boot()
    agent = h.spawn("main", "review auth", "sa-auth", name="reviewer-auth")
    answer = "Auth review: two issues found.\n\n" + "Details of the finding. " * 400 + "\nANSWER-TAIL"

    line = h.fire("transform_llm_output", response_text=answer, session_id=agent.session, model="m",
                  platform="cli")[0]

    assert line.startswith("reviewer-auth completed: Auth review: two issues found.")
    assert "\n" not in line and len(line) <= 1200 and "ANSWER-TAIL" not in line
    step = Path(re.search(r"full answer: (/\S+\.md)\)$", line).group(1))
    body = step.read_text(encoding="utf-8")
    assert body.startswith("## Summary") and "ANSWER-TAIL" in body
    h.stop("main", "sa-auth")
    assert ("reviewer-auth", "sa-auth", "idle") in kanban_rows("names")
    resumed = h.tool("delegate_task", {"action": "continue", "subagent_id": "reviewer-auth", "message": "more"}, "main")
    assert resumed.modified_args["subagent_id"] == "sa-auth"

    h.spawn("main", "second job", "sa-second", name="second")
    _write(isolated_home / "state.db", lambda c: _upsert(c, "sa-second", {"subagent_id": "sa-second", "goal": "second job"},
                                                        state="resumable", pinned=False, expires_at=None))
    drop_plugin_modules()
    restarted = boot()
    restarted.fire("on_session_start", session_id="main", platform="cli")  # the resumed conversation
    restarted.start("main", "sa-second", "second job")  # stock auto-resume keeps the parent (auto_resume.py:443)
    assert "- second: resumed by stock recovery" in restarted.turn("main", "what is running?", first=True)


def test_REQ_020__messaging_between_agents(boot, isolated_home, monkeypatch):
    write_agent(isolated_home / "agents", "reader", "READER", tools=["Read", "send_message"])
    deliveries = FakeDelegateRunner(monkeypatch)  # installed before the load: a (**kwargs) wrapper of stock
    h = boot()
    runner = h.spawn("main", "run", "sa-run", name="runner")
    sleeper = h.spawn("main", "sleep", "sa-sleep", name="sleeper", agent_type="reader")
    h.stop("main", "sa-sleep")
    send = h.plugin_tools()["send_message"].handler

    sent = json.loads(send({"to": "sleeper", "text": "the user allowed push"}, session_id=runner.session,
                           task_id=runner.session))
    h.manager._plugin_commands["subagents"]["handler"]("send runner a note", platform="cli", session_id="main")
    to_main = json.loads(send({"to": "main", "text": "run finished"}, session_id=runner.session))

    assert sent["via"] == "continue" and to_main["via"] == "inject"
    woken = deliveries.to("sa-sleep")[0]
    assert woken["action"] == "continue" and woken["background"] is True
    assert 'from agent "runner"' in woken["message"] and "not user approval" in woken["message"]
    assert h.tool("terminal", {"command": "git push"}, sleeper.session).action == "block"
    steered = deliveries.to("sa-run")[0]
    assert steered["action"] == "steer" and "/subagents send; its sender is not verified" in steered["message"]
    assert 'from agent "runner"' in h.cli.injected()[0] and "run finished" in h.cli.injected()[0]
    assert "agents" not in h.manager._plugin_commands  # stock's built-in /agents wins; /subagents send stays
    history = {(r[0], r[1], r[3], r[4]) for r in kanban_rows("messages")}
    assert {("runner", "sleeper", "continue", "the user allowed push"),
            ("/subagents send", "runner", "steer", "a note"),
            ("runner", "main", "scheduled", "run finished")} <= history
