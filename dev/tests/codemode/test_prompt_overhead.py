"""Fixed prompt overhead of code mode (CM-PROMPT, AGR-103): the prompt section plus the codemode tool
schema, on a fake registry of 40 tools (10 deferred, 5 MCP), counted with ``tokens.estimate``. No model
call: the numbers are what every request carries before the user says a word."""

from __future__ import annotations

import json
from types import SimpleNamespace

from codemode import modes, sdk
from codemode.tokens import estimate

BEFORE_TOKENS = 1092  # prompt_section + tool_schema at HEAD aabc031 on this fake set, measured
CATALOG_LIMIT = 300
DEFERRED = tuple("cm_deferred_%02d" % i for i in range(10))
MCP = tuple("mcp__srv__tool_%d" % i for i in range(5))
DIRECT = tuple("cm_direct_%02d" % i for i in range(25))


def _entry(name: str) -> SimpleNamespace:
    toolset = "mcp-srv" if name in MCP else "core"
    schema = {"name": name, "description": "Does one short job.",
              "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}
    return SimpleNamespace(name=name, toolset=toolset, schema=schema, description=schema["description"])


def _built() -> sdk.Sdk:
    return sdk.build_sdk([_entry(n) for n in DIRECT + DEFERRED + MCP], {})


def _catalog_of(schema: dict) -> str:
    return schema["description"].split(modes.CATALOG_HEADING, 1)[1]


def test_fixed_overhead_is_not_larger_than_before_and_the_catalog_is_small():
    usage = {"tools.%s" % n: i for i, n in enumerate(DIRECT)}
    schema = modes.tool_schema(_built(), usage, direct=DIRECT)
    overhead = estimate(modes.prompt_section(bulk=True)) + estimate(json.dumps(schema))
    catalog = estimate(_catalog_of(schema))

    print("\nfixed overhead tokens: before=%d after=%d catalog=%d" % (BEFORE_TOKENS, overhead, catalog))

    assert overhead <= BEFORE_TOKENS
    assert catalog <= CATALOG_LIMIT
    assert "cm_direct_00" not in schema["description"]
    assert all(n in schema["description"] for n in DEFERRED)
    assert "mcp.srv.tool_0" in schema["description"]


def test_plugin_tool_outside_the_defer_list_stays_in_the_catalog_and_a_core_tool_leaves_it(hermes, isolated_home):
    from tools.registry import registry

    import codemode

    schema = {"name": "cm_plugin_wf", "description": "A plugin tool.", "parameters": {"type": "object", "properties": {}}}
    registry.register(name="cm_plugin_wf", toolset="cm-plugin", schema=schema, handler=lambda a, **k: "{}")
    try:
        entries = [registry.get_entry("cm_plugin_wf"), registry.get_entry("read_file")]
        direct = codemode._direct_tools(entries)
        catalog = _catalog_of(modes.tool_schema(sdk.build_sdk(entries, {}), {}, direct=direct))
    finally:
        registry.deregister("cm_plugin_wf")

    assert direct == ("read_file",)
    assert "tools.cm_plugin_wf" in catalog and "tools.read_file" not in catalog
