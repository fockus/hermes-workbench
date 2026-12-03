"""Seams of code-mode (design.md § Contract) checked against the installed Hermes and the pinned
Monty, plus the registration rules of the plugin skeleton: loading it stays cheap and never touches
the stock execute_code tool (REQ-001, REQ-005)."""

import inspect
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from cm_fakes import FakeContext
from codemode import register

REPO = Path(__file__).resolve().parents[2]
CONTEXT_METHODS = {
    "register_tool": ("name", "toolset", "schema", "handler"),
    "register_system_prompt_section": ("id", "content"),
    "register_cli_command": ("name", "help", "setup_fn", "handler_fn"),
    "register_hook": ("hook_name", "callback"),
    "get_config": ("key", "default"),
}
CALL_PARAMETERS = ("function_name", "function_args", "task_id", "tool_call_id", "session_id", "turn_id",
                   "user_task", "enabled_tools", "skip_pre_tool_call_hook")


def _params(fn) -> list[str]:
    return [p for p in inspect.signature(fn).parameters if p != "self"]


def test_plugin_context_offers_the_registration_methods(hermes):
    from hermes_cli.plugins_context import PluginContext

    for name, expected in CONTEXT_METHODS.items():
        method = getattr(PluginContext, name, None)
        assert callable(method), name
        assert _params(method)[:len(expected)] == list(expected), name


def test_handle_function_call_takes_the_nested_call_parameters(hermes):
    import model_tools

    signature = inspect.signature(model_tools.handle_function_call)
    assert list(signature.parameters)[:2] == ["function_name", "function_args"]
    assert set(CALL_PARAMETERS) <= set(signature.parameters)
    assert signature.return_annotation in (str, "str")


def test_handle_function_call_runs_a_registered_tool_with_the_session_id(fake_tools):
    import model_tools

    fake_tools.add("cm_seam_echo", lambda args: {"echo": args["text"]}, {"text": {"type": "string"}})

    out = model_tools.handle_function_call("cm_seam_echo", {"text": "hi"}, session_id="cm-seam-session")

    assert json.loads(out) == {"echo": "hi"}
    assert [(c["args"], c.get("session_id")) for c in fake_tools.calls] == [({"text": "hi"}, "cm-seam-session")]


def test_registry_lists_entries_schemas_and_definitions(hermes):
    from tools.registry import registry

    entries = {e.name: e for e in registry.get_all_entries()}
    assert {"read_file", "patch", "execute_code", "terminal"} <= set(entries)
    assert entries["read_file"].toolset == "file"
    schema = registry.get_schema("read_file")
    assert schema["name"] == "read_file" and "path" in schema["parameters"]["properties"]
    assert _params(registry.get_definitions)[:1] == ["tool_names"]
    definitions = registry.get_definitions({"read_file"}, quiet=True)
    assert [d["function"]["name"] for d in definitions] == ["read_file"]


def _call(name: str, **args) -> SimpleNamespace:
    """The call object Hermes's planner reads: ``.function.name`` and JSON ``.function.arguments``."""
    return SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def test_batch_planner_runs_reads_in_parallel_and_serializes_writes_to_one_path(hermes, tmp_path):
    from agent.tool_dispatch_helpers import _batch_admission, _plan_tool_batch_segments

    assert _params(_plan_tool_batch_segments) == ["tool_calls", "execution_cwd"]
    assert _params(_batch_admission) == ["tool_call", "execution_cwd"]
    reads = [_call("read_file", path=str(tmp_path / ("r%d.txt" % i))) for i in range(3)]
    patches = [_call("patch", path=str(tmp_path / "same.txt"), old_string="a", new_string=str(i)) for i in range(2)]

    name, paths, writer = _batch_admission(reads[0], None)
    segments = _plan_tool_batch_segments(reads + patches, execution_cwd=tmp_path)

    assert (name, writer) == ("read_file", False) and len(paths) == 1
    assert _batch_admission(_call("terminal", command="ls"), None) is None
    assert segments[0] == ("parallel", reads + patches[:1])
    assert all(not (kind == "parallel" and patches[0] in calls and patches[1] in calls) for kind, calls in segments)
    assert [c for _, calls in segments for c in calls] == reads + patches


def test_tool_executor_caps_parallel_workers_at_8(hermes):
    from agent.tool_executor import _MAX_TOOL_WORKERS

    assert _MAX_TOOL_WORKERS == 8


def test_register_leaves_stock_execute_code_registered_unchanged(hermes):
    from tools.registry import registry

    before = registry.get_entry("execute_code")
    snapshot = (before.handler, before.toolset, json.dumps(before.schema, sort_keys=True))
    ctx = FakeContext()

    register(ctx)

    after = registry.get_entry("execute_code")
    assert after is before
    assert (after.handler, after.toolset, json.dumps(after.schema, sort_keys=True)) == snapshot
    assert "execute_code" not in ctx.tools


def test_importing_the_plugin_loads_neither_monty_nor_hermes():
    probe = ("import sys; sys.path.insert(0, sys.argv[1]); import codemode; "
             "print(sorted(m for m in sys.modules if m.split('.')[0] in "
             "('pydantic_monty', 'model_tools', 'tools', 'agent', 'hermes_cli') or m.startswith('codemode.')))")

    out = subprocess.run([sys.executable, "-I", "-c", probe, str(REPO)], capture_output=True, text=True,
                         timeout=60, check=True)

    assert out.stdout.strip() == "[]"


LOADER_PROBE = """
import importlib, importlib.util, sys, types
plugin_dir = sys.argv[1]
repo = plugin_dir.rsplit("/", 1)[0]
sys.path[:] = [p for p in sys.path if p not in ("", ".", repo)]
parent = types.ModuleType("hermes_plugins")
parent.__path__ = []
sys.modules["hermes_plugins"] = parent
spec = importlib.util.spec_from_file_location("hermes_plugins.codemode", plugin_dir + "/__init__.py",
                                              submodule_search_locations=[plugin_dir])
module = importlib.util.module_from_spec(spec)
sys.modules["hermes_plugins.codemode"] = module
spec.loader.exec_module(module)

class Ctx:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None
    def get_config(self, key, default=None):
        return default

module.register(Ctx())
importlib.import_module("hermes_plugins.codemode.deps")
print("loaded", "codemode" in sys.modules)
"""


def test_plugin_loads_and_registers_the_way_the_hermes_loader_imports_it():
    """hermes_cli/plugins_loader.py imports the plugin as hermes_plugins.codemode, repo root off sys.path."""
    out = subprocess.run([sys.executable, "-I", "-c", LOADER_PROBE, str(REPO / "codemode")], capture_output=True,
                         text=True, timeout=60)

    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "loaded False"


def test_pinned_monty_suspends_sdk_calls_as_futures_resumed_by_id(monty):
    pm = monty.pm
    tools = pm.ExternalModule({"read_file": lambda path: None}, stubs="async def read_file(path: str) -> str: ...\n")
    code = "import asyncio\nimport tools\nawait asyncio.gather(tools.read_file(path='a'), tools.read_file(path='b'))"
    calls = {}

    with pm.Monty(binary_path=monty.binary) as pool, pool.checkout(external_modules={"tools": tools},
                                                                   type_check=True) as session:
        snap = session.feed_start(code)
        while not isinstance(snap, pm.MontyComplete):
            if isinstance(snap, pm.FunctionSnapshot) and snap.is_os_function:
                snap = snap.resume_auto()
            elif isinstance(snap, pm.FunctionSnapshot):
                calls[snap.call_id] = (snap.function_name, snap.kwargs)
                snap = snap.resume({"future": ...})
            else:
                assert isinstance(snap, pm.FutureSnapshot) and sorted(snap.pending_call_ids) == sorted(calls)
                snap = snap.resume({i: {"return_value": "text of " + calls[i][1]["path"]} for i in calls})

    assert sorted(calls.values(), key=str) == [("tools.read_file", {"path": "a"}), ("tools.read_file", {"path": "b"})]
    assert snap.output == ["text of a", "text of b"]
