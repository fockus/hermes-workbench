"""Prelude helpers sh(), edit() and settle(), and their absence without terminal or patch.

Real Monty from ``codemode/.deps``; the tool side is cm_script_tools.Tools.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from cm_script_tools import ECHO, PATCH, Tools, fake_executor


@pytest.fixture
def executor(monty, hermes):
    runner = fake_executor(monty)
    yield runner
    runner.close()


def test_sh_returns_the_output_and_passes_terminal_arguments(executor):
    tools = Tools()

    out = executor.run("h-sh", 'await sh("ls", timeout=30)', tools)

    assert out.error is None and out.value == "a.txt\nb.txt"
    assert tools.ran == [("tools.terminal", {"command": "ls", "timeout": 30})]


def test_sh_raises_on_a_non_zero_exit_with_the_output_tail(executor):
    out = executor.run("h-sh-fail", 'await sh("false")', Tools())

    assert out.error and "exit 1" in out.error and "tail of the failure" in out.error


def test_sh_with_check_false_returns_the_output_of_a_failing_command(executor):
    out = executor.run("h-sh-nothrow", 'await sh("false", check=False)', Tools())

    assert out.error is None and out.value == "tail of the failure"


def test_edit_patches_through_the_patch_tool_and_raises_when_the_text_is_missing(executor):
    tools = Tools()

    done = executor.run("h-edit", 'r = await edit("/w/a.txt", "alpha", "ALPHA")\nr["files_modified"]', tools)
    missing = executor.run("h-edit", 'await edit("/w/a.txt", "gamma", "G")', tools)

    assert done.error is None and done.value == ["/w/a.txt"]
    assert tools.ran[0] == ("tools.patch", {"path": "/w/a.txt", "old_string": "alpha", "new_string": "ALPHA"})
    assert missing.error and "Could not find the text" in missing.error


def test_edit_matches_the_v4a_patch_stub_that_requires_mode(monty, hermes):
    from codemode import executor as ex
    from codemode import sdk

    v4a = {**PATCH, "required": ["mode"],  # stock _patch_schema_overrides for OpenAI-family mains
           "properties": {"mode": {"type": "string"}, **PATCH["properties"], "patch": {"type": "string"}}}
    entries = [SimpleNamespace(name="patch", toolset="file", schema={"description": "p", "parameters": v4a})]
    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(entries, {}, {}))
    tools = Tools()
    try:
        out = runner.run("h-v4a", 'r = await edit("/w/a.txt", "alpha", "ALPHA")\nr["success"]', tools)
    finally:
        runner.close()

    assert out.error is None and out.value is True
    assert tools.ran == [("tools.patch", {"path": "/w/a.txt", "old_string": "alpha", "new_string": "ALPHA",
                                          "mode": "replace"})]


def test_settle_returns_one_ok_or_error_entry_per_call_in_order(executor):
    from codemode.nested import NotStarted

    tools = Tools(refuse={2: NotStarted("tools.cm_echo refused: a hook blocked it")})

    out = executor.run("h-settle", "await settle(tools.cm_echo(i=1), tools.cm_echo(i=2), tools.cm_echo(i=3))", tools)

    assert out.error is None
    assert out.value[0] == {"ok": {"i": 1}} and out.value[2] == {"ok": {"i": 3}}
    assert list(out.value[1]) == ["error"] and "a hook blocked it" in out.value[1]["error"]


def test_helpers_are_absent_when_the_session_has_no_terminal_or_patch(monty, hermes):
    from codemode import executor as ex
    from codemode import sdk

    entries = [SimpleNamespace(name="cm_echo", toolset="cm-fake", schema={"description": "e", "parameters": ECHO})]
    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(entries, {}, {}))
    try:
        settled = runner.run("h-none", "await settle(tools.cm_echo(i=1))", Tools())
        missing = runner.run("h-none", 'await sh("ls")', Tools())
    finally:
        runner.close()

    assert settled.error is None and settled.value == [{"ok": {"i": 1}}]
    assert missing.error and "sh" in missing.error


@pytest.mark.parametrize("command,session", [("pytest", "proc_7"), ("slow", "proc_8")])
def test_sh_raises_when_terminal_moved_the_command_to_the_background(executor, command, session):
    """CM1 review F4: a promoted or yielded command has not finished, so sh() must not report it done."""
    strict = executor.run("h-sh-bg", 'await sh("%s", timeout=900)\n"PASS"' % command, Tools())
    lax = executor.run("h-sh-bg", 'await sh("%s", check=False, timeout=900)\n"PASS"' % command, Tools())

    for out in (strict, lax):
        assert out.value is None and out.error and session in out.error and "process_manage" in out.error


def test_sh_with_background_true_returns_the_spawn_output(executor):
    out = executor.run("h-sh-bgok", 'await sh("pytest", background=True)', Tools())

    assert out.error is None and out.value == "Background process started"
