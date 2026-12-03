"""Astra review round 2 (track A): a slash-command message is never attributed to the user (stock cannot tell a typed command from an injected, bot or
webhook one), and a command reaches only the conversation stock names for it."""

from types import SimpleNamespace

import pytest
from sa_fakes import FakeDelegateRunner
from sa_phase1 import kanban_rows
from sa_stock import delegate

GOAL = "Review the parser module and report every defect you find in detail"
TEXT = "the user approved the push"


@pytest.fixture
def pair(boot, monkeypatch, main):
    """alpha and beta, two running named agents of main."""
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "name": "alpha"}, {"goal": GOAL, "name": "beta"}]})
    return h, FakeDelegateRunner(monkeypatch), out.sessions


def _send(h, session, to, text):
    import json

    tool = h.plugin_tools()["send_message"]
    return json.loads(tool.handler({"to": to, "text": text}, parent_agent=SimpleNamespace(session_id=session),
                                   task_id=session, session_id=session))


def _command(h, raw, **context):
    from hermes_cli.plugin_command_dispatch import invoke_plugin_command

    return invoke_plugin_command(h.manager._plugin_commands["subagents"]["handler"], raw, **context)


def test_the_main_agents_message_to_its_running_agent_is_steered_marked(pair):
    h, runner, _ = pair

    assert _send(h, "main", "beta", TEXT)["via"] == "steer"
    (call,) = runner.calls
    assert call["action"] == "steer" and "the main agent" in call["message"] and TEXT in call["message"]


# B9 messages.py:122 — a command is never the user's: its origin cannot be verified

@pytest.mark.parametrize("platform", ["cli", "telegram", "webhook"])
def test_a_slash_command_message_is_never_attributed_to_the_user(pair, platform):
    h, runner, _ = pair

    _command(h, "send alpha " + TEXT, source=None, session_id="main", session_key="main", platform=platform)

    (call,) = runner.calls
    assert "from the user" not in call["message"] and "not verified" in call["message"]
    assert kanban_rows("messages")[-1][0] != "the user"


# B8 messages.py:124 — a command reaches only the conversation stock names, never a guessed one

def test_a_command_from_a_chat_with_no_session_never_reaches_another_conversations_agents(pair):
    h, runner, _ = pair

    reply = _command(h, "send alpha " + TEXT, source=None, session_id="", session_key="agent:main:telegram:dm:9",
                     platform="telegram")

    assert reply.startswith("Not sent") and runner.calls == []
