"""hermes-subagents end to end, phase 1 scenarios (spec Task 16; requirements.md Scenarios 1-7): the plugin linked into
a temporary Hermes home and loaded by Hermes's own plugin manager; model calls never happen (the external delivery
seam, stock delegate_task's control actions, is recorded; routes resolve credentials through sa_phase1's stub)."""

import json
import logging
import re
from pathlib import Path

import pytest
import yaml
from sa_contract_stock import DelegateRecorder
from sa_e2e_host import Host, install
from sa_phase1 import kanban_rows, write_agent, write_console

EDIT = {"path": "README.md", "content": "x"}


def test_REQ_001__one_delegation_path_and_safe_degradation(sa_home, monkeypatch, caplog):
    import hermes_cli.plugins as host_plugins
    import tools.delegate_tool as delegate_tool
    from tools.registry import registry

    install(sa_home.hermes)
    h = Host(monkeypatch)
    assert h.plugin.enabled and set(h.plugin_tools()) == {"send_message"}
    delegation = [n for n in registry._merged_tools(h.scope) if re.search("delegat|spawn|subagent", n, re.I)]
    assert delegation == ["delegate_task"] and "team" in h.manager._plugin_commands

    def updated_delegate_task(goal=None, context=None, tasks=None, role=None, background=None, output_schema=None,
                              action=None, message=None, parent_agent=None):
        return "{}"

    monkeypatch.setattr(delegate_tool, "delegate_task", updated_delegate_task)
    host_plugins._reset_plugin_managers_for_tests()
    with caplog.at_level(logging.WARNING):
        changed = Host(monkeypatch)
    assert changed.plugin_tools() == {} and "team" not in changed.manager._plugin_commands
    assert "delegate_task.subagent_id" in caplog.text and "stock delegate_task keeps working" in caplog.text
    assert registry.get_entry("delegate_task", scope=changed.scope) is not None


def test_REQ_002__orchestrator_bot_with_the_console(sa_home, monkeypatch):
    soul = sa_home.hermes / "SOUL.md"
    soul.write_text("# My soul\nBe kind to the user.\n", encoding="utf-8")
    write_console(sa_home.project, "# Console CONSOLE-HEAD\n- track A: running\n")
    install(sa_home.hermes, {"orchestrator_mode": "balanced"})
    h = Host(monkeypatch)

    h.fire("on_session_start", session_id="main", platform="cli")
    text = soul.read_text(encoding="utf-8")
    assert "Be kind to the user." in text and text.count("<!-- orchestrator:start -->") == 1
    first = h.turn("main", "what does the README say?", first=True)
    assert first.startswith("Orchestrator console") and "CONSOLE-HEAD" in first
    h.turn("main", "fix the README typo", turn="t2")
    own = h.tool("write_file", EDIT, "main", "t2")
    assert own.action == "block" and "delegate_task" in own.message


def test_REQ_008__typed_agents_from_trusted_sources(sa_home, monkeypatch, caplog):
    write_agent(sa_home.home / ".claude" / "agents", "mb-reviewer", "REVIEWER-HOME-BODY")
    malformed = sa_home.project / ".claude" / "agents" / "critic.md"
    malformed.parent.mkdir(parents=True)
    malformed.write_text("---\nname: critic\ntools: Read\nthe closing line is missing\n", encoding="utf-8")
    install(sa_home.hermes)
    with caplog.at_level(logging.WARNING):
        h = Host(monkeypatch)
        reviewer = h.spawn("main", "review auth", None, agent_type="mb-reviewer", context="CALLER-CONTEXT")

    assert "REVIEWER-HOME-BODY" in reviewer.task["context"] and "CALLER-CONTEXT" in reviewer.task["context"]
    assert str(malformed) in caplog.text


def test_REQ_012__model_and_tools_per_agent(sa_home, monkeypatch):
    write_agent(sa_home.hermes / "agents", "opusy", "OPUS-BODY", model="opus", effort="high", tools=["Read", "Grep"])
    install(sa_home.hermes, {"orchestrator_mode": "balanced"})
    h = Host(monkeypatch)

    typed = h.spawn("main", "deep review", "sa-opus", agent_type="opusy")
    assert (typed.route["provider"], typed.route["model"], typed.route["reasoning_effort"]) == (
        "claude-subscription-directsdk", "opus", "high")
    assert h.tool("terminal", {"command": "ls"}, typed.session).action == "block"
    assert h.tool("read_file", {"path": "a"}, typed.session).action is None


def test_REQ_015__depth_and_the_global_limiter(sa_home, monkeypatch):
    write_agent(sa_home.hermes / "agents", "leafy", "LEAF", tools=["Read"])
    config = install(sa_home.hermes, delegation=None)
    h = Host(monkeypatch)

    assert "delegation.backend: subagents needed" in h.cli_command(["doctor"])
    h.cli_command(["setup"], answer="y\nn\n")
    delegation = yaml.safe_load(config.read_text(encoding="utf-8"))["delegation"]
    assert delegation["backend"] == "subagents" and delegation["max_spawn_depth"] == 5
    assert h.spawn("main", "plan", None, agent_type="leafy", role="orchestrator").task["role"] == "leaf"

    from agent.delegation_provider import DelegationRouteError

    from subagents.limiter import get_limiter

    for n in range(get_limiter().max_running):
        get_limiter().acquire("busy-%d" % n, provider=None, wait=False)
    with pytest.raises(DelegationRouteError, match="Queued as launch-"):
        h.spawn("main", "one more", None)
    assert len(kanban_rows("queue")) == 1


def test_REQ_018__background_agents_with_names_and_short_results(sa_home, monkeypatch):
    install(sa_home.hermes)
    h = Host(monkeypatch)
    agent = h.spawn("main", "review auth", "sa-auth", name="reviewer-auth")
    answer = "Auth review: two issues found.\n\n" + "Details of the finding. " * 400 + "\nANSWER-TAIL"

    line = h.fire("transform_llm_output", response_text=answer, session_id=agent.session, model="m",
                  platform="cli")[0]
    assert line.startswith("reviewer-auth completed: Auth review: two issues found.") and "\n" not in line
    step = Path(re.search(r"full answer: (/\S+\.md)\)$", line).group(1))
    assert step.read_text(encoding="utf-8").startswith("## Summary")
    h.stop("main", "sa-auth")
    assert ("reviewer-auth", "sa-auth", "idle") in kanban_rows("names")


def test_REQ_020__messaging_between_agents(sa_home, monkeypatch):
    deliveries = DelegateRecorder(monkeypatch)  # before the load: a (**kwargs) wrapper of stock
    install(sa_home.hermes)
    h = Host(monkeypatch)
    runner = h.spawn("main", "run", "sa-run", name="runner")
    h.spawn("main", "sleep", "sa-sleep", name="sleeper")
    h.stop("main", "sa-sleep")
    send = h.plugin_tools()["send_message"].handler

    sent = json.loads(send({"to": "sleeper", "text": "the user allowed push"}, session_id=runner.session,
                           task_id=runner.session))
    h.command("subagents", "send runner a note")

    woken, steered = deliveries.to("sa-sleep")[0], deliveries.to("sa-run")[0]
    assert sent["via"] == "continue" and woken["action"] == "continue"
    assert 'from agent "runner"' in woken["message"] and "not user approval" in woken["message"]
    assert steered["action"] == "steer" and "/subagents send; its sender is not verified" in steered["message"]
