"""SDK generator and catalog (spec Task 5; REQ-006, REQ-008, REQ-009, REQ-010).

The SDK is built from the real Hermes registry with fake tools added to it (two MCP servers, a
plugin tool, a stop-listed workflow tool) up to 120 session tools; the generated stubs and the
in-sandbox helpers are exercised in a real Monty session.
"""

import json
import math
import os

import pytest
from cm_fakes import FakeTools

STOP = ("codemode", "execute_code", "clarify", "tool_search", "tool_describe", "tool_call", "workflow",
        "todo_list", "memory", "session_search", "computer_use")
TYPED = {"path": {"type": "string"}, "limit": {"type": "integer"}, "tags": {"type": "array", "items": {"type": "string"}},
         "mode": {"type": ["string", "null"]}, "from": {"type": "number"}}
RESULT_SCHEMA = {"type": "object", "properties": {"count": {"type": "integer"},
                                                  "items": {"type": "array", "items": {"type": "string"}}}}
FILLER = " ".join(["Returns structured records for the catalog budget test."] * 5)


def tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


@pytest.fixture
def family(fake_tools, monkeypatch):
    """120 session tools: built-ins, a typed tool, plugin tools, two MCP servers, a stop-listed workflow."""
    extra = [FakeTools("mcp-github"), FakeTools("mcp-linear"), FakeTools("cm-workflow")]
    fake_tools.add("cm_typed", lambda a: {}, TYPED, required=["path"])
    fake_tools.add("cm_search_target", lambda a: {}, description="Balances the quokkaledger accounts.")
    extra[0].add("mcp_github_list_runs", lambda a: {"runs": []})
    extra[0].add("mcp_github_get_run", lambda a: {})
    extra[1].add("mcp_linear_list_issues", lambda a: {})
    extra[2].add("workflow", lambda a: {})
    i = 0
    while len(fake_tools.registry.get_all_entries()) < 120:
        fake_tools.add("cm_more_%03d" % i, lambda a: {}, description="Catalog tool %d. %s" % (i, FILLER))
        i += 1
    import hermes_cli.plugins as plugins

    table = {"mb-status": {"handler": lambda raw="": "ok", "description": "Memory bank status.", "plugin": "mb"}}
    monkeypatch.setattr(plugins, "get_plugin_commands", lambda: table)
    yield fake_tools
    for tools in extra:
        tools.close()


def test_sdk_stop_listed_tools_absent_and_families_namespaced(family):
    from codemode import sdk

    built = sdk.session_sdk()
    names = built.all_tools

    assert {"tools.read_file", "tools.cm_typed", "mcp.github.list_runs", "mcp.github.get_run",
            "mcp.linear.list_issues", "commands.mb_status"} <= set(names)
    assert not [n for n in names if n.split(".")[-1] in STOP]
    assert len([n for n in names if not n.startswith("commands.")]) >= 120 - len(STOP)
    assert built.resolve("mcp.github.list_runs").target == "mcp_github_list_runs"
    assert built.resolve("commands.mb_status").target == "mb-status"
    assert built.resolve("tools.terminal").target == "terminal"  # AGR-026


def test_sdk_stub_types_come_from_the_json_schema(family):
    from codemode import sdk

    tool = sdk.session_sdk(served=False).resolve("tools.cm_typed")  # the registry schema, before Hermes sanitises it

    assert "async def cm_typed(path: str, " in tool.stub
    for part in ("limit: int = ...", "tags: list[str] = ...", "mode: str | None = ...", "from_: float = ...",
                 ") -> Any:"):
        assert part in tool.stub
    assert tool.arguments(("a.txt",), {"from_": 1.5, "limit": 3}) == {"path": "a.txt", "from": 1.5, "limit": 3}


def test_sdk_declared_result_schema_becomes_the_return_type(family):
    from codemode import sdk

    family.add("cm_schema_tool", lambda a: {})
    sdk.register_result_schema("cm_schema_tool", RESULT_SCHEMA)
    try:
        stub = sdk.session_sdk().resolve("tools.cm_schema_tool").stub
    finally:
        sdk.RESULT_SCHEMAS.pop("cm_schema_tool", None)

    assert "-> CmSchemaToolResult:" in stub
    assert "count: int" in stub and "items: list[str]" in stub


def test_catalog_stays_within_budget_and_lists_by_name_whatever_the_usage(family):
    from codemode import sdk

    built = sdk.session_sdk()
    catalog = built.catalog({"tools.cm_more_020": 5, "tools.read_file": 2}, budget_tokens=3000)
    small = built.catalog({}, budget_tokens=200)

    assert tokens(catalog) <= 3000 and tokens(small) <= 200
    assert catalog.index("tools.cm_more_000") < catalog.index("tools.cm_more_020") < catalog.index("tools.read_file")
    assert catalog == built.catalog({"tools.read_file": 9}, budget_tokens=3000)
    assert small.splitlines()[0].startswith(sorted(built.all_tools)[0] + "(")
    assert "tools.read_file" not in small
    assert small.splitlines()[-1].startswith("+%d more: search_tools(" % (len(built.all_tools) - len(small.splitlines()) + 1))


def test_catalog_leaves_out_direct_tools_but_keeps_mcp_tools(family):
    from codemode import sdk

    built = sdk.session_sdk()
    catalog = built.catalog({}, direct=("read_file", "cm_typed", "mcp_github_list_runs"))

    assert "tools.read_file(" not in catalog and "tools.cm_typed(" not in catalog
    assert "mcp.github.list_runs(" in catalog and "tools.cm_more_000(" in catalog
    assert "tools.read_file" in built.all_tools  # still callable and found by search_tools


def test_parse_result_turns_json_text_into_objects():
    from codemode import sdk

    assert sdk.parse_result('{"items": [1, 2]}') == {"items": [1, 2]}
    assert sdk.parse_result("bank ok") == "bank ok"
    assert sdk.parse_result({"already": "parsed"}) == {"already": "parsed"}


def test_usage_counts_persist_privately_across_loads(isolated_home):
    from codemode import usage

    usage.record(["tools.read_file", "tools.read_file", "mcp.github.list_runs"], usage.usage_path())
    usage.record(["tools.read_file"], usage.usage_path())

    assert usage.load() == {"tools.read_file": 3, "mcp.github.list_runs": 1}
    assert os.stat(usage.usage_path()).st_mode & 0o777 == 0o600
    assert str(usage.usage_path()).startswith(str(isolated_home))


def _drive(pm, session, code):
    """Run ``code``; every external call is answered with a future resolving to its own name."""
    seen = []
    snap = session.feed_start(code)
    while not isinstance(snap, pm.MontyComplete):
        if isinstance(snap, pm.FunctionSnapshot) and snap.is_os_function:
            snap = snap.resume_auto()
        elif isinstance(snap, pm.FunctionSnapshot):
            seen.append((snap.function_name, dict(snap.kwargs)))
            snap = snap.resume({"future": ...})
        else:
            snap = snap.resume({i: {"return_value": json.dumps({"id": i})} for i in snap.pending_call_ids})
    return snap.output, seen


def test_stubs_and_helpers_run_in_monty_with_type_check(family, monty):
    from codemode import sdk

    built = sdk.session_sdk()
    with monty.pm.Monty(binary_path=str(monty.binary), max_processes=1) as pool:
        with pool.checkout(type_check=True, type_check_format="concise",
                           external_modules=built.external_modules()) as session:
            _drive(monty.pm, session, built.prelude())
            found, _ = _drive(monty.pm, session, 'search_tools("quokkaledger")')
            described, _ = _drive(monty.pm, session, 'describe_tool("tools.cm_search_target")')
            listed, _ = _drive(monty.pm, session, "len(ALL_TOOLS)")
            _, calls = _drive(monty.pm, session, 'await tools.cm_typed(path="a", limit=2)\n'
                                                 'await mcp.github.list_runs()\nawait commands.mb_status("--brief")')
            with pytest.raises(monty.pm.MontyTypingError, match="raed_file"):
                _drive(monty.pm, session, 'await tools.raed_file(path="a")')

    assert found[0] == "tools.cm_search_target"
    assert "async def cm_search_target(" in described
    assert listed == len(built.all_tools)
    assert [name for name, _ in calls] == ["tools.cm_typed", "mcp.github.list_runs", "commands.mb_status"]


def test_the_sdk_types_a_tool_with_the_schema_hermes_serves_after_dynamic_overrides(hermes, monty, monkeypatch):
    import agent.auxiliary_client as aux
    from codemode import executor as ex
    from codemode import sdk

    monkeypatch.setattr(aux, "_read_main_provider", lambda: "openai")  # an OpenAI-family main: V4A patch mode
    monkeypatch.setattr(aux, "_read_main_model", lambda: "gpt-5")
    built = sdk.session_sdk(frozenset({"patch"}))
    ran = []
    runner = ex.Executor(monty.binary, lambda: built)
    try:
        out = runner.run("cm-dyn", 'await tools.patch(mode="patch", patch="*** Begin Patch\\n*** End Patch")',
                         lambda calls: ran.extend(c.tool.arguments(c.args, c.kwargs) for c in calls) or [{}])
    finally:
        runner.close()

    assert {"mode", "patch"} <= {p.name for p in built.resolve("tools.patch").params}
    assert out.error is None and ran == [{"mode": "patch", "patch": "*** Begin Patch\n*** End Patch"}]


def test_declared_scalar_array_and_optional_key_results_are_typed_as_declared(hermes, monty):
    from types import SimpleNamespace

    from codemode import executor as ex
    from codemode import sdk

    entries = [SimpleNamespace(name=n, toolset="cm-fake", schema={"description": n, "parameters": {}})
               for n in ("cm_count", "cm_names", "cm_obj")]
    schemas = {"cm_count": {"type": "integer"}, "cm_names": {"type": "array", "items": {"type": "string"}},
               "cm_obj": {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"},
                                                                              "b": {"type": "string"}}}}
    built = sdk.build_sdk(entries, {}, schemas)
    runner = ex.Executor(monty.binary, lambda: built)
    answers = {"tools.cm_count": 3, "tools.cm_names": ["x"], "tools.cm_obj": {"a": 1}}
    try:
        good = runner.run("cm-rt", "n = await tools.cm_count()\nr = await tools.cm_obj()\n[n + r['a'], "
                          "(await tools.cm_names())[0].upper()]", lambda calls: [answers[c.name] for c in calls])
        wrong = runner.run("cm-rt", "(await tools.cm_count()).upper()", lambda calls: [3 for _ in calls])
    finally:
        runner.close()

    assert "-> int:" in built.resolve("tools.cm_count").stub
    assert "-> list[str]:" in built.resolve("tools.cm_names").stub
    obj = built.resolve("tools.cm_obj").stub
    assert "a: int" in obj and "b: str" in obj and "total=False" in obj
    assert good.error is None and good.value == [4, "X"]
    assert wrong.error and "upper" in wrong.error and wrong.calls == []


def test_names_that_normalise_alike_get_distinct_sdk_names_and_keep_their_targets(hermes):
    from types import SimpleNamespace

    from codemode import sdk

    params = {"type": "object", "properties": {"max-items": {"type": "integer"}, "max_items": {"type": "string"}}}
    entries = [SimpleNamespace(name=n, toolset="cm-fake", schema={"description": n, "parameters": params})
               for n in ("cm_dup", "cm-dup")]
    built = sdk.build_sdk(entries, {}, {})

    names = sorted(n for n in built.all_tools if n.startswith("tools.cm_dup"))
    targets = sorted(built.resolve(n).target for n in names)
    tool = built.resolve(names[0])
    assert len(names) == 2 and targets == ["cm-dup", "cm_dup"]
    assert len(tool.params) == 2 and {p.name for p in tool.params} == {"max-items", "max_items"}
    assert len({p.py for p in tool.params}) == 2


WRITER = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from codemode import usage
for _ in range(150):
    usage.record(["tools.cm_shared"], Path(sys.argv[2]))
"""


def test_usage_increments_from_two_processes_both_survive(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path

    repo, target = str(Path(__file__).resolve().parents[2]), str(tmp_path / "usage.json")
    procs = [subprocess.Popen([sys.executable, "-I", "-c", WRITER, repo, target]) for _ in range(2)]
    codes = [p.wait(60) for p in procs]

    assert codes == [0, 0]
    assert json.loads(Path(target).read_text()) == {"tools.cm_shared": 300}


def test_usage_path_is_fixed_when_the_runtime_is_built_not_at_write_time(monty, fake_tools, isolated_home,
                                                                       tmp_path, monkeypatch):
    import json

    from codemode import runtime as rt

    fake_tools.add("cm_counted", lambda a: {"ok": 1})
    runtime = rt.Runtime(monty.binary)
    later = tmp_path / "later-home"
    later.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(later))  # what a bench that ended before the script did
    try:
        reply = runtime.handle({"code": "await tools.cm_counted()\n1"})
    finally:
        runtime.close()

    assert json.loads(reply)["error"] is None
    assert json.loads((isolated_home / "codemode" / "usage.json").read_text()) == {"tools.cm_counted": 1}
    assert not (later / "codemode").exists()
