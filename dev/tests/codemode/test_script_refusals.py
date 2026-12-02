"""The calls a script did not get run, and a human refusal stopping the script (AGR-047 H2/H3/M1,
AGR-048 M2).

Real Monty from ``codemode/.deps``; the tool side is cm_script_tools.Tools.
"""

from __future__ import annotations

import json

import pytest
from cm_script_tools import Tools, fake_executor


@pytest.fixture
def executor(monty, hermes):
    runner = fake_executor(monty)
    yield runner
    runner.close()


def test_a_refused_call_the_script_caught_is_listed_in_a_successful_result(executor):
    from codemode.nested import NotStarted
    from codemode.result import shape

    tools = Tools(refuse={7: NotStarted("tools.cm_echo refused: a hook blocked the write")})
    code = "try:\n    await tools.cm_echo(i=7)\nexcept Exception:\n    pass\nawait tools.cm_echo(i=8)\n'done'"

    out = executor.run("h-refused", code, tools)
    obj = json.loads(shape(out, "h-refused").to_json())

    assert out.error is None and out.value == "done"
    assert out.refused == ["tools.cm_echo refused: a hook blocked the write"]
    assert "not run (1)" in obj["logs"] and "a hook blocked the write" in obj["logs"]


def test_a_failed_script_lists_its_not_started_calls_in_the_error(executor):
    from codemode.nested import NotStarted
    from codemode.result import shape

    tools = Tools(refuse={3: NotStarted("tools.cm_echo was not started: the session ended")})

    out = executor.run("h-notstarted", "await tools.cm_echo(i=1)\nawait tools.cm_echo(i=3)", tools)
    error = json.loads(shape(out, "h-notstarted").to_json())["error"]

    assert "nested calls started (1): tools.cm_echo" in error
    assert "not run (1)" in error and "the session ended" in error


def test_a_human_refusal_stops_the_whole_script_even_when_it_is_caught(executor):
    tools = Tools()
    code = ("try:\n    await sh('rm -rf build')\nexcept BaseException:\n    pass\n"
            "await tools.cm_echo(i=1)\n'finished anyway'")

    out = executor.run("h-human", code, tools)

    assert tools.names() == ["tools.terminal"]
    assert out.stopped == "refused" and out.value is None
    assert "the user refused tools.terminal" in out.error and "ask the user" in out.error.lower()


def test_an_uncaught_human_refusal_stops_the_script_with_the_same_message(executor):
    out = executor.run("h-human-raw", "await tools.terminal(command='rm -rf build')\n1", Tools())

    assert out.stopped == "refused"
    assert "the user refused tools.terminal" in out.error and "ask the user" in out.error.lower()


@pytest.mark.parametrize("by_user", [True, False])
def test_only_a_human_refusal_is_classified_as_one(hermes, by_user):
    from tools.approval import _ACTION_GATE, _COMMAND_GATE

    from codemode import nested

    texts = ([_COMMAND_GATE.cli_denied.format(description="d", breaker=""),
              _COMMAND_GATE.transport_denied.format(breaker=""),
              _COMMAND_GATE.gateway_refused.format(reason="denied by user", reason_addendum="",
                                                   timeout_addendum="", breaker=""),
              _ACTION_GATE.cli_denied.format(description="d"),
              "Edit approval denied by ACP client; file was not modified."]
             if by_user else
             [_COMMAND_GATE.cli_timeout.format(breaker=""),
              _COMMAND_GATE.gateway_refused.format(reason="timed out without user response", reason_addendum="",
                                                   timeout_addendum="", breaker=""),
              "BLOCKED: tool write_file needs approval but no interactive user or gateway is present",
              "BLOCKED: this command matches the user-defined deny rule 'rm' (approvals.deny in config.yaml).",
              "a plugin hook blocked this call"])

    made = [nested.refused("tools.x", text) for text in texts]

    assert all(isinstance(m, nested.NotStarted) for m in made)
    assert all(isinstance(m, nested.UserRefused) is by_user for m in made), texts


def test_a_human_refusal_of_a_protected_file_edit_stops_the_script(executor):
    """CM1 review F2: the protected-file guard's 'was denied by the user.' is a human's no."""
    tools = Tools()
    code = 'await settle(edit("/w/AGENTS.md", "alpha", "X"))\nawait tools.cm_echo(i=1)\n"finished anyway"'

    out = executor.run("h-protected", code, tools)

    assert tools.names() == ["tools.patch"]
    assert out.stopped == "refused" and out.value is None


def test_a_blocked_terminal_call_is_refused_not_started(executor):
    """CM1 review F6: status=blocked means terminal never ran the command."""
    code = 'try:\n    await sh("denyrule")\nexcept Exception:\n    pass\n"caught"'

    out = executor.run("h-blocked", code, Tools())

    assert out.error is None and out.value == "caught"
    assert out.calls == [] and len(out.refused) == 1 and "deny rule" in out.refused[0]


def test_a_call_after_a_human_refusal_is_listed_as_not_run(executor):
    tools = Tools()
    code = "try:\n    await sh('rm -rf build')\nfinally:\n    await tools.cm_echo(i=1)\n"

    out = executor.run("h-human-finally", code, tools)

    assert out.stopped == "refused" and tools.names() == ["tools.terminal"]
    assert out.refused[0].startswith("tools.terminal refused")
    assert out.refused[1:] == [out.refused[1]] and out.refused[1].startswith("tools.cm_echo was not started: the user refused")


def test_the_call_over_the_call_limit_is_listed_as_not_run(executor):
    tools = Tools()

    out = executor.run("h-limit", "# codemode: calls=1\nawait tools.cm_echo(i=1)\nawait tools.cm_echo(i=2)\n", tools)

    assert out.stopped == "calls" and out.calls == ["tools.cm_echo"]
    assert len(out.refused) == 1 and out.refused[0].startswith("tools.cm_echo was not started: ")
