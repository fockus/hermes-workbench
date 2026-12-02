"""Task 14 wiring of ``register(ctx)`` (REQ-001, 020, 024, 029, 031, 035): bulk in the script SDK and in the
prompt section, ``hermes codemode patch|eval|doctor`` with the hook state in doctor, and ``codemode.api``
(``available()``, ``run_limits(session_id, seconds, tool_calls)``) for ultracode.

The recording FakeContext covers the registrations; the stock PluginManager (cm_stock.py) the loaded module.
"""

import json
import logging
from types import SimpleNamespace

import pytest
from cm_fakes import FakeContext
from cm_stock import StockHermes, run_cli

import codemode
from codemode import api, limits, modes

LOOP_150 = "for i in range(150):\n    await tools.cm_w2_echo(i=i)\n'done'"


@pytest.fixture
def core_tools(hermes, monkeypatch):
    import toolsets

    monkeypatch.setattr(toolsets, "_HERMES_CORE_TOOLS", list(toolsets._HERMES_CORE_TOOLS))
    return toolsets


@pytest.fixture
def plugged(core_tools, monty):
    ctx = FakeContext()
    codemode.register(ctx)
    yield ctx
    for callback in ctx.unload:
        callback()


@pytest.fixture
def echo(fake_tools):
    fake_tools.add("cm_w2_echo", lambda args: {"i": args.get("i")}, {"i": {"type": "integer"}})
    return fake_tools


def _run(ctx, code: str, session: str) -> dict:
    return json.loads(ctx.tools["codemode"]["handler"]({"code": code}, session_id=session, task_id=session))


def _end(ctx, session: str) -> None:
    for name, callback in ctx.hooks:
        if name == "on_session_finalize":
            callback(session_id=session)


def test_register_puts_bulk_into_the_prompt_section_and_the_script_sdk(plugged):
    render = plugged.sections[modes.SECTION_ID]
    script = ('r = await bulk([{"id": "a"}], lambda it, key: None, lambda it: "applied", lambda it: it["id"])\n'
              'r["confirmed"]')

    out = _run(plugged, script, "cm-w2-bulk")

    assert render({"session_id": "cm-w2-s"}) == modes.prompt_section(bulk=True)
    assert (out["error"], json.loads(out["result_json"])) == (None, ["a"])


def test_hermes_codemode_parses_patch_eval_and_doctor(plugged):
    for command in ("patch", "eval", "doctor"):
        rc, out = run_cli(plugged.cli, "codemode", command, "--help")
        assert rc == 0 and command in out, (command, out)


def test_run_limits_raises_the_ceiling_for_that_session_only(plugged, echo):
    api.CodeModeAPI().run_limits("cm-rl-a", 900, 200)

    raised = _run(plugged, LOOP_150, "cm-rl-a")
    raised_calls = len(echo.calls)
    other = _run(plugged, LOOP_150, "cm-rl-b")

    assert (raised["error"], json.loads(raised["result_json"])) == (None, "done") and raised_calls == 150
    assert "call limit" in other["error"] and len(echo.calls) - raised_calls == 100


def test_run_limits_are_clamped_to_the_ceiling_refuse_nonsense_and_end_with_the_session(plugged, echo):
    codemode_api = api.CodeModeAPI()

    codemode_api.run_limits("cm-rl-c", 5000, 999)
    clamped = api.session_limits("cm-rl-c")
    _end(plugged, "cm-rl-c")

    assert (clamped.seconds, clamped.calls) == (limits.CEILING.seconds, limits.CEILING.calls)
    assert api.session_limits("cm-rl-c") == limits.DEFAULT_LIMITS
    for bad in ((0, 10), (10, -1), ("x", 10), (float("nan"), 10), (1, 0.5), (1, True)):
        with pytest.raises(ValueError):
            codemode_api.run_limits("cm-rl-d", *bad)


def test_run_limits_raise_the_tool_deadline_of_that_session(plugged, monkeypatch):
    from codemode import caller

    api.CodeModeAPI().run_limits("cm-rl-e", 900, 200)
    floors = {}
    for session in ("cm-rl-e", "cm-rl-f"):
        monkeypatch.setattr(caller, "calling_agent", lambda s=session: SimpleNamespace(session_id=s))
        floors[session] = api.deadline_floor({"code": "1"})

    assert floors["cm-rl-e"] >= 900 + limits.NESTED_WAIT_SECONDS > floors["cm-rl-f"]


def test_available_is_true_once_registered_and_false_after_unload_or_without_monty(core_tools, monty, monkeypatch,
                                                                                    tmp_path):
    from codemode import deps

    ctx = FakeContext()
    codemode.register(ctx)
    registered = api.CodeModeAPI().available()
    for callback in ctx.unload:
        callback()
    unloaded = api.CodeModeAPI().available()
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path / "no-deps")
    codemode.register(FakeContext())

    assert (registered, unloaded, api.CodeModeAPI().available()) == (True, False, False)


def test_a_changed_handle_function_call_signature_leaves_codemode_unregistered_and_unavailable(core_tools, monkeypatch,
                                                                                              caplog):
    import model_tools

    monkeypatch.setattr(model_tools, "handle_function_call", lambda function_name, function_args: "{}")
    ctx = FakeContext()

    with caplog.at_level(logging.WARNING):
        codemode.register(ctx)

    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert (ctx.tools, ctx.cli) == ({}, {})
    assert len(warned) == 1 and "handle_function_call" in warned[0]
    assert api.CodeModeAPI().available() is False


@pytest.mark.parametrize("present", [False, True])
def test_doctor_reports_the_dependency_and_the_tool_list_hook(plugged, monkeypatch, present):
    from codemode import patcher

    monkeypatch.setattr(patcher, "hook_present", lambda: present)

    rc, doctor = run_cli(plugged.cli, "codemode", "doctor")

    assert rc == 0 and "pydantic-monty: " in doctor
    if present:
        assert "tool-list hook: present" in doctor
    else:
        assert "tool-list hook: absent" in doctor and modes.PATCH_COMMAND in doctor


@pytest.fixture
def stock(monty, monkeypatch):
    hermes = StockHermes(monkeypatch, "codemode")
    yield hermes
    hermes.close()


def test_a_child_agent_gets_codemode_and_the_loaded_plugin_offers_its_api(stock):
    import model_tools
    from tools.delegate_tool_toolsets import _resolve_child_toolsets

    parent = SimpleNamespace(enabled_toolsets=["file", "codemode"], disabled_toolsets=[])
    enabled, disabled = _resolve_child_toolsets(parent, None, "leaf")
    names = [d["function"]["name"] for d in
             model_tools.get_tool_definitions(enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=True)]
    loaded_api = __import__(stock.module().__name__ + ".api", fromlist=["CodeModeAPI"])

    assert "codemode" in names
    assert loaded_api.CodeModeAPI().available() is True
    assert stock.call("1 + 2", "cm-w2-child")["result_json"] == "3"
