"""Phase 1 wiring of ``register(ctx)`` (spec Task 15): the codemode tool over executor, bridge and
result shaping, the on-mode prompt section, ``hermes codemode doctor|eval``, the session hooks,
the register-time seam checks, codemode kept declared under tool_search and given to child agents.
bulk and api.py joined in Task 14 (test_wiring.py); snapshot resume is deferred (Task 13).

Registry-bound cases load the plugin through the stock PluginManager (cm_stock.py); the rest use
the recording FakeContext.
"""

import importlib.util
import json
import logging
import sys
import time
import types
from types import SimpleNamespace

import pytest
from cm_fakes import FakeContext
from cm_stock import StockHermes, run_cli

import codemode
from codemode import deps, modes

SESSION_HOOKS = {"on_session_start", "on_session_finalize", "on_session_reset", "on_session_delete"}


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
def stock(monty, monkeypatch):
    hermes = StockHermes(monkeypatch, "codemode")
    yield hermes
    hermes.close()


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def _hooks(ctx) -> dict:
    found: dict = {}
    for name, callback in ctx.hooks:
        found.setdefault(name, []).append(callback)
    return found


def test_register_wires_the_tool_the_prompt_section_the_cli_and_the_session_hooks(plugged):
    tool = plugged.tools["codemode"]

    assert tool["toolset"] == modes.TOOLSET == "codemode"
    assert tool["schema"]["name"] == "codemode" and tool["schema"]["parameters"]["required"] == ["code"]
    assert set(plugged.sections) == {modes.SECTION_ID}
    assert set(plugged.cli) == {"codemode"}
    assert SESSION_HOOKS <= set(_hooks(plugged))
    assert len(plugged.unload) == 1
    assert plugged.sections[modes.SECTION_ID]({"session_id": "cm-w-s"}) == modes.prompt_section(bulk=True)  # Task 14


def test_the_handler_runs_a_script_through_the_bridge_and_records_usage(plugged, fake_tools, isolated_home):
    fake_tools.add("cm_w_echo", lambda args: {"echo": args["text"]}, {"text": {"type": "string"}})
    handler = plugged.tools["codemode"]["handler"]

    out = json.loads(handler({"code": 'r = await tools.cm_w_echo(text="hi")\nr["echo"]'}, task_id="cm-w1",
                             session_id="cm-w1"))

    assert (out["error"], json.loads(out["result_json"])) == (None, "hi")
    assert out["metrics"].startswith("calls 1 ")
    assert [(c["name"], c.get("session_id")) for c in fake_tools.calls] == [("cm_w_echo", "cm-w1")]
    assert json.loads((isolated_home / "codemode" / "usage.json").read_text()) == {"tools.cm_w_echo": 1}


def test_the_handler_refuses_a_call_without_code(plugged):
    out = json.loads(plugged.tools["codemode"]["handler"]({"code": "  "}, session_id="cm-w2"))

    assert "code" in out["error"]


@pytest.mark.parametrize("hook", ["on_session_finalize", "on_session_reset", "on_session_delete"])
def test_a_session_end_hook_closes_that_session_repl_only(plugged, hook):
    handler = plugged.tools["codemode"]["handler"]
    for session in ("cm-end-a", "cm-end-b"):
        handler({"code": "x = 41"}, session_id=session)

    for callback in _hooks(plugged)[hook]:
        callback(session_id="cm-end-a")

    ended = json.loads(handler({"code": "x + 1"}, session_id="cm-end-a"))
    kept = json.loads(handler({"code": "x + 1"}, session_id="cm-end-b"))
    assert ended["error"] and "x" in ended["error"]
    assert (kept["error"], kept["result_json"]) == (None, "42")


def test_register_opens_no_pool_and_session_start_opens_it_in_the_background(core_tools, monty):
    ctx = FakeContext()
    start = time.monotonic()
    codemode.register(ctx)
    registered_in = time.monotonic() - start
    runtime = ctx.tools["codemode"]["handler"].__self__
    try:
        opened_by_register = runtime.is_open
        for callback in _hooks(ctx)["on_session_start"]:
            callback()
        deadline = time.monotonic() + 30
        while not runtime.is_open and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (opened_by_register, runtime.is_open) == (False, True)
        assert registered_in < 5.0, "register took %.2fs; Hermes stops a plugin load at 10 s" % registered_in
    finally:
        for callback in ctx.unload:
            callback()
    assert not runtime.is_open


def test_a_changed_handle_function_call_signature_registers_nothing_and_warns_once(core_tools, monkeypatch, caplog):
    import model_tools

    monkeypatch.setattr(model_tools, "handle_function_call", lambda function_name, function_args: "{}")
    ctx = FakeContext()

    with caplog.at_level(logging.WARNING):
        codemode.register(ctx)

    assert (ctx.tools, ctx.sections, ctx.cli, ctx.hooks, ctx.unload) == ({}, {}, {}, [], [])
    warned = _warnings(caplog)
    assert len(warned) == 1 and "handle_function_call" in warned[0]


def _importing_model_tools(monkeypatch, origin: str) -> types.ModuleType:
    """sys.modules as the plugin loader leaves it: model_tools runs plugin discovery from its own
    import, so it is registered but has no handle_function_call yet."""
    spec = importlib.util.spec_from_file_location("model_tools", origin)
    half = importlib.util.module_from_spec(spec)
    spec._initializing = True  # what importlib marks while the module body runs
    monkeypatch.setitem(sys.modules, "model_tools", half)
    return half


def test_register_during_the_model_tools_import_checks_the_signature_in_its_source(core_tools, monty, monkeypatch):
    import model_tools

    half = _importing_model_tools(monkeypatch, model_tools.__spec__.origin)
    ctx = FakeContext()

    codemode.register(ctx)

    assert "codemode" in ctx.tools
    assert sys.modules["model_tools"] is half and not hasattr(half, "handle_function_call")
    for callback in ctx.unload:
        callback()


def test_a_changed_signature_in_the_model_tools_source_registers_nothing(core_tools, monkeypatch, tmp_path, caplog):
    source = tmp_path / "model_tools.py"
    source.write_text("def handle_function_call(function_name, function_args, task_id=None):\n    return ''\n")
    _importing_model_tools(monkeypatch, str(source))
    ctx = FakeContext()

    with caplog.at_level(logging.WARNING):
        codemode.register(ctx)

    assert (ctx.tools, ctx.cli) == ({}, {})
    assert len(_warnings(caplog)) == 1 and "session_id" in _warnings(caplog)[0]


def test_missing_monty_registers_only_doctor_and_names_the_install_script(core_tools, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path / "no-deps")
    ctx = FakeContext()

    with caplog.at_level(logging.WARNING):
        codemode.register(ctx)

    assert (ctx.tools, ctx.sections, set(ctx.cli)) == ({}, {}, {"codemode"})
    warned = _warnings(caplog)
    assert len(warned) == 1 and "scripts/codemode-deps.sh hermes" in warned[0]


def test_a_refused_prompt_section_reaches_the_loader_and_registers_no_tool(core_tools, monty):
    class Refusing(FakeContext):
        def register_system_prompt_section(self, id, content, **kw):
            raise ValueError("system prompt section 'codemode' is already registered by plugin 'other'")

    ctx = Refusing()

    with pytest.raises(ValueError, match="already registered"):  # the stock loader disposes the rest
        codemode.register(ctx)

    assert "codemode" not in ctx.tools  # nothing callable without its prompt and session-end cleanup
    for callback in ctx.unload:
        callback()


def test_a_refused_session_end_hook_leaves_no_callable_tool(core_tools, monty):
    class Refusing(FakeContext):
        def register_hook(self, hook_name, callback, **kw):
            if hook_name == "on_session_reset":
                raise ValueError("hook refused")
            super().register_hook(hook_name, callback, **kw)

    ctx = Refusing()

    with pytest.raises(ValueError, match="hook refused"):  # stock rollback: test_host_isolation.py
        codemode.register(ctx)

    assert "codemode" not in ctx.tools
    for callback in ctx.unload:
        callback()


def test_the_prompt_section_is_left_out_of_the_direct_eval_baseline(plugged):
    render = plugged.sections[modes.SECTION_ID]

    assert render({"session_id": "codemode-eval-direct-0123abcd"}) == ""
    assert render({"session_id": "cm-w-session"}) == modes.prompt_section(bulk=True)


def test_the_stock_loader_imports_the_plugin_as_hermes_plugins_codemode_and_registers_it(stock):
    module = stock.module()

    # a second Hermes home in the same process gets the slug with a __home_<hash> suffix
    assert stock.loaded["codemode"].error is None and module.__name__.startswith("hermes_plugins.codemode")
    assert stock.tool_entry().toolset == "codemode"
    assert stock.call("2 + 40", "cm-stock-1")["result_json"] == "42"
    assert [s for s in stock.sections("cm-stock-1") if "codemode" in s] == [modes.prompt_section(bulk=True).strip()]
    assert callable(module.register_result_schema)


def test_codemode_stays_declared_when_tool_search_defers_plugin_tools(stock):
    import model_tools
    import toolsets
    from tools.tool_search import is_deferrable_tool_name

    names = [d["function"]["name"] for d in model_tools.get_tool_definitions(quiet_mode=True)]

    assert is_deferrable_tool_name("codemode") is False
    assert "codemode" in names and "tool_search" in names
    assert toolsets._HERMES_CORE_TOOLS.count("codemode") == 1


def test_a_changed_core_tool_list_keeps_codemode_registered_and_doctor_warns(monty, monkeypatch, caplog):
    import toolsets

    monkeypatch.setattr(toolsets, "_HERMES_CORE_TOOLS", tuple(toolsets._HERMES_CORE_TOOLS))
    ctx = FakeContext()

    with caplog.at_level(logging.WARNING):
        codemode.register(ctx)
    rc, doctor = run_cli(ctx.cli, "codemode", "doctor")

    assert "codemode" in ctx.tools
    assert len(_warnings(caplog)) == 1 and "tool_search" in _warnings(caplog)[0]
    assert "codemode itself is deferrable" in doctor
    for callback in ctx.unload:
        callback()


def test_hermes_codemode_mounts_doctor_and_eval(stock):
    rc, doctor = stock.cli("codemode", "doctor")
    eval_rc, eval_out = stock.cli("codemode", "eval", "--tasks", "no-such-task")

    assert rc == 0
    assert "pydantic-monty: 1.6.0" in doctor and "mode: on" in doctor
    assert "tools.tool_search.defer: [" in doctor
    assert (eval_rc, "unknown eval task no-such-task" in eval_out) == (2, True)


def test_child_agents_get_codemode_with_their_other_tools(stock):
    import model_tools
    from tools.delegate_tool_toolsets import _resolve_child_toolsets

    parents = [SimpleNamespace(enabled_toolsets=["file", "web", "codemode"], disabled_toolsets=[]),
               SimpleNamespace(enabled_toolsets=None, disabled_toolsets=[],
                               valid_tool_names=["read_file", "web_search", "codemode"])]
    for parent in parents:
        enabled, disabled = _resolve_child_toolsets(parent, None, "leaf")
        names = [d["function"]["name"] for d in
                 model_tools.get_tool_definitions(enabled_toolsets=enabled, disabled_toolsets=disabled,
                                                  quiet_mode=True)]
        assert {"codemode", "read_file"} <= set(names), (enabled, names)

    assert stock.call("1 + 2", "cm-child-session")["result_json"] == "3"
