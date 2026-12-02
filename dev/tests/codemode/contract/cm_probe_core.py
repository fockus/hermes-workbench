"""Observations for REQ-001..REQ-010 and REQ-033, taken from the real plugin (see cm_contract_bench)."""

from __future__ import annotations

import importlib.metadata
import json
import sys
from pathlib import Path

from cm_contract_bench import bench, fire, import_product, plugin, product_attr
from cm_contract_support import text, value

TYPED_PROPS = {"path": {"type": "string"}, "limit": {"type": "integer"}}
RESULT_SCHEMA = {"type": "object", "required": ["count"],
                 "properties": {"count": {"type": "integer"}, "items": {"type": "array", "items": {"type": "string"}}}}


def _monty() -> dict:
    mods = [m for n, m in list(sys.modules.items())
            if m is not None and (n.startswith("pydantic_monty") or n == "monty" or n.startswith("monty."))]
    files = [f for f in (getattr(m, "__file__", None) for m in mods) if f]
    if not files:
        return {"loaded": False}
    file = next((f for f in files if "/codemode/.deps/cp" in f), files[0])
    site = Path(file).parent.parent
    versions = [d.version for d in importlib.metadata.distributions(path=[str(site)])
                if (d.metadata["Name"] or "").lower().replace("_", "-") == "pydantic-monty"]
    return {"loaded": True, "file": file, "version": versions[0] if versions else None}


def observe_req_001(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        ctx = plugin(b, "REQ-001")
        out = ctx.run("x = 2\nx * 21")
        return {"registered": list(ctx.tools), "result": out, "monty": _monty()}


def _fake_deps(root: Path, version: str | None) -> Path:
    folder = root / ("cp%d%d" % sys.version_info[:2])
    folder.mkdir(parents=True)
    if version:
        info = folder / ("pydantic_monty-%s.dist-info" % version)
        info.mkdir()
        (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pydantic-monty\nVersion: %s\n" % version)
        (folder / "pydantic_monty").mkdir()
        (folder / "pydantic_monty" / "__init__.py").write_text("__version__ = %r\n" % version)
    return root


def observe_req_002(tmp_path, monkeypatch) -> dict:
    seen = {}
    with bench(tmp_path, monkeypatch) as b:
        for case, version in (("missing", None), ("wrong", "1.5.0")):
            root = _fake_deps(tmp_path / ("deps-" + case), version)
            if version is None:
                monkeypatch.setitem(sys.modules, "pydantic_monty", None)
            else:
                monkeypatch.delitem(sys.modules, "pydantic_monty", raising=False)

            def prepare(mod, root=root):
                deps = import_product("REQ-002", "codemode.deps", fresh=False)
                product_attr("REQ-002", deps, "DEPS_ROOT")
                monkeypatch.setattr(deps, "DEPS_ROOT", root)

            ctx = plugin(b, "REQ-002", needs_deps=False, prepare=prepare)
            seen[case] = {"registered": list(ctx.tools), "doctor": ctx.cli_run("doctor")}
    return seen


def observe_req_003(tmp_path, monkeypatch) -> dict:
    canary = "cm-canary-5521"
    with bench(tmp_path, monkeypatch) as b:
        monkeypatch.setenv("CM_CANARY", canary)
        sentinel = tmp_path / "written-by-script.txt"
        ctx = plugin(b, "REQ-003")
        scripts = {
            "fs_read": 'open("/etc/hosts").read()',
            "fs_write": 'open(%r, "w").write("x")' % str(sentinel),
            "env": 'import os\nos.environ.get("CM_CANARY")',
            "net": 'import socket\nsocket.create_connection(("127.0.0.1", 9))',
            "subprocess": 'import subprocess\nsubprocess.run(["true"])',
            "allowed": "import asyncio\n1 + 1",
        }
        cases = {name: ctx.run(code, "cm-s3") for name, code in scripts.items()}
        return {"cases": cases, "canary": canary, "written": sentinel.exists()}


def observe_req_004(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        ctx = plugin(b, "REQ-004")
        scripts = {"import": "x = 1\ny = 2\nimport requests\n", "builtin": "x = 1\nopen('notes.txt')\n",
                   "syntax": "x = 1\ny = = 2\nz = 3\n"}
        cases = {name: ctx.run(code, "cm-s4-%s" % name) for name, code in scripts.items()}
        return {"cases": cases, "expect": {"import": (3, "requests"), "builtin": (2, "open"), "syntax": (2, None)}}


def observe_req_005(tmp_path, monkeypatch) -> dict:
    def snap(entry) -> dict:
        if entry is None:
            return {"present": False}
        return {"present": True, "handler": id(entry.handler), "schema": json.dumps(entry.schema, sort_keys=True, default=str)}

    with bench(tmp_path, monkeypatch) as b:
        before = snap(b.registry.get_entry("execute_code"))
        ctx = plugin(b, "REQ-005")
        ctx.run("1 + 1", "cm-s5")
        blocks = []
        for cb in ctx.hooks.get("pre_tool_call", []):
            got = fire(cb, tool_name="execute_code", args={"code": "print(1)"}, session_id="cm-s5", task_id="cm-s5",
                       tool_call_id="c-5", turn_id="t-5")
            if isinstance(got, dict) and got.get("action") == "block":
                blocks.append(got.get("message"))
        return {"before": before, "after": snap(b.registry.get_entry("execute_code")), "ctx_tools": list(ctx.tools),
                "override_attempts": list(ctx.overrides), "hook_blocks": blocks}


def _family(b) -> None:
    """120 session tools: the built-ins plus plugin tools, two MCP servers and a stop-listed workflow tool."""
    b.add("cm_typed_read", lambda a: {"path": a.get("path")}, TYPED_PROPS, required=["path"])
    b.add("cm_plugin_tool", lambda a: {"ok": True}, toolset="cm-plugin")
    b.add("workflow", lambda a: {}, toolset="cm-workflow")
    for server, tools in (("github", ("list_runs", "get_run")), ("linear", ("list_issues",))):
        for tool in tools:
            b.add("mcp_%s_%s" % (server, tool), lambda a: {"runs": [{"id": "run-7"}]}, toolset="mcp-" + server)
    for i in range(max(0, 120 - len(b.registry.get_all_entries()))):
        b.add("cm_more_%02d" % i, lambda a: {"i": 1})


def observe_req_006(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        _family(b)
        ctx = plugin(b, "REQ-006")
        expected = ["tools.cm_typed_read", "tools.cm_plugin_tool", "mcp.github.list_runs", "mcp.github.get_run",
                    "mcp.linear.list_issues", "tools.read_file", "tools.web_search", "tools.terminal"]
        expected += ["tools.%s" % n for n in b.added if n.startswith("cm_more_")]
        all_tools = value(ctx.run("ALL_TOOLS", "cm-s6"))
        stub = value(ctx.run('describe_tool("tools.cm_typed_read")', "cm-s6"))
        return {"all_tools": all_tools if isinstance(all_tools, list) else None, "expected": expected,
                "describe": {"tools.cm_typed_read": stub if isinstance(stub, str) else ""},
                "typed_params": {"tools.cm_typed_read": [("path", "str"), ("limit", "int")]}}


def observe_req_007(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.override("execute_code", lambda a: {"output": "1"})
        b.override("clarify", lambda a: {"answer": "yes"})
        b.record_pre_hooks()
        ctx = plugin(b, "REQ-007")
        cases = {"execute_code": ctx.run('await tools.execute_code(code="print(1)")', "cm-s7"),
                 "clarify": ctx.run('await tools.clarify(question="ok?")', "cm-s7")}
        dispatched = [n for n, _ in b.hooked] + [c["name"] for c in b.calls]
        return {"cases": cases, "dispatched": dispatched}


def observe_req_008(tmp_path, monkeypatch) -> dict:
    command_calls: list[str] = []
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_json_tool", lambda a: {"items": [1, 2, 3]})
        b.add("mcp_github_list_runs", lambda a: {"runs": [{"id": "run-7"}]}, toolset="mcp-github")
        b.plugin_commands({"mb-status": lambda raw="", **kw: command_calls.append(raw) or "bank ok"})
        b.record_pre_hooks()
        ctx = plugin(b, "REQ-008")
        out = ctx.run('a = await tools.cm_json_tool()\nb = await mcp.github.list_runs()\n'
                      'c = await commands.mb_status("--brief")\n[a["items"][1], b["runs"][0]["id"], c]', "cm-s8")
        return {"out": out, "expected": [2, "run-7", "bank ok"], "tools_expected": ["cm_json_tool", "mcp_github_list_runs"],
                "dispatched": [n for n, _ in b.hooked] + [c["name"] for c in b.calls], "command_calls": command_calls}


def observe_req_009(tmp_path, monkeypatch) -> dict:
    filler = " ".join(["Returns structured records for the contract catalog budget test."] * 5)
    with bench(tmp_path, monkeypatch) as b:
        for i in range(40):
            b.add("cm_cat_%02d" % i, lambda a: {"ok": 1}, description="Catalog tool %d. %s" % (i, filler))
        b.add("cm_zz_hot", lambda a: {"hot": 1}, description="The tool this user calls most. " + filler)
        b.add("cm_search_target", lambda a: {"ok": 1}, description="Balances the quokkaledger accounts. " + filler)
        b.add("mcp_ledger_list_entries", lambda a: {"ok": 1}, toolset="mcp-ledger")
        first = plugin(b, "REQ-009")
        first.run("\n".join(["await tools.cm_zz_hot()"] * 5) + "\n1", "cm-s9")
        ctx = plugin(b, "REQ-009")
        desc = (ctx.tools["codemode"].schema.get("description") if "codemode" in ctx.tools else "") or ""
        # read_file is a core tool every request declares; plugin and MCP tools are deferred by tool_search
        return {"description": desc, "expect_listed": ["tools.cm_zz_hot", "tools.cm_search_target", "mcp.ledger.list_entries"],
                "expect_absent": ["tools.read_file"], "keyword": "quokkaledger", "search_target": "tools.cm_search_target",
                "search": value(ctx.run('search_tools("quokkaledger")', "cm-s9b")),
                "described": value(ctx.run('describe_tool("tools.cm_search_target")', "cm-s9b")),
                "all_tools": value(ctx.run("ALL_TOOLS", "cm-s9b"))}


def observe_req_010(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_schema_tool", lambda a: {"count": 2, "items": ["a", "b"]})

        def prepare(mod):
            product_attr("REQ-010", mod, "register_result_schema")("cm_schema_tool", RESULT_SCHEMA)

        ctx = plugin(b, "REQ-010", prepare=prepare)
        stub = value(ctx.run('describe_tool("tools.cm_schema_tool")', "cm-s10"))
        return {"typed": stub if isinstance(stub, str) else text(ctx.run("1", "cm-s10")), "typed_name": "cm_schema_tool",
                "fields": [("count", ["int"]), ("items", ["list[str]", "List[str]"])]}


def observe_req_033(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_echo", lambda a: {"i": a.get("i")}, {"i": {"type": "integer"}}, required=["i"])
        ctx = plugin(b, "REQ-033")
        ctx.run("def helper():\n    return 1\n", "cm-s33")
        scripts = {"misspelled": "a = await tools.cm_echo(i=1)\nb = await tools.raed_file(path='x')\n",
                   "bad_arg": "a = await tools.cm_echo(i=1)\nb = await tools.cm_echo(wrong_arg=2)\n",
                   "repl_name": "a = await tools.cm_echo(i=1)\nb = helpr()\n"}
        cases, dispatched = {}, {}
        for name, code in scripts.items():
            before = len(b.calls)
            cases[name] = ctx.run(code, "cm-s33")
            dispatched[name] = len(b.calls) - before
        return {"cases": cases, "dispatched": dispatched,
                "expect": {"misspelled": (2, "raed_file"), "bad_arg": (2, "wrong_arg"), "repl_name": (2, "helpr")}}
