"""Phase 1 integration of code-mode over the real wiring (spec Task 15, scenarios 1-4).

The plugin is loaded by the stock PluginManager as ``hermes_plugins.codemode`` with the repo root
off sys.path (cm_stock.py); every codemode call goes through ``model_tools.handle_function_call``,
nested calls through the real registry, real built-in tools (read_file, patch, write_file) and
the stock pre_tool_call and approval paths. Fake tools stand in only for MCP servers, other
plugins and a tool that hands out a secret. Scenario 4 also loads the compaction plugin, whose
spill folder and transform_tool_result hook are the live ones.
"""

import json
import logging
import re
import shutil
import threading
import time

import pytest
from cm_stock import StockHermes
from tools.registry import registry

TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
RESULT_SCHEMA = {"type": "object", "required": ["count"],
                 "properties": {"count": {"type": "integer"}, "items": {"type": "array", "items": {"type": "string"}}}}
FILLER = " ".join(["Returns structured records for the integration catalog budget."] * 4)


@pytest.fixture
def stock(monty, fake_tools, monkeypatch):
    made: list[StockHermes] = []

    def load(*plugins, **kw) -> StockHermes:
        hermes = StockHermes(monkeypatch, *plugins, **kw)
        made.append(hermes)
        return hermes

    yield load
    for hermes in reversed(made):
        hermes.close()


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


def _names_line(error: str, line: int) -> bool:
    """Monty diagnostics name the line as ``main.py:<line>:<col>``, host refusals as ``line <n>``."""
    return re.search(r"(main\.py:|line )%d\b" % line, error or "") is not None


def _names(**kw) -> list[str]:
    import model_tools

    return [d["function"]["name"] for d in model_tools.get_tool_definitions(quiet_mode=True, **kw)]


def _instrument(monkeypatch, name: str, delay: float, seen: dict) -> None:
    """Wrap a real tool's handler to time its calls (the real handler still does the work)."""
    entry = registry.get_entry(name)
    real = entry.handler

    def timed(args, **kw):
        with seen["lock"]:
            seen["active"] += 1
            seen["peak"] = max(seen["peak"], seen["active"])
        start = time.monotonic()
        try:
            time.sleep(delay)
            return real(args, **kw)
        finally:
            with seen["lock"]:
                seen["active"] -= 1
            seen.setdefault(name, []).append((start, time.monotonic()))

    monkeypatch.setattr(entry, "handler", timed)


def test_REQ_001__sandboxed_codemode_tool(stock, fake_tools, project, monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("CM_INTEGRATION_CANARY", "cm-canary-0451")
    for i in range(3):
        fake_tools.add("cm_part_%d" % i, lambda args, i=i: {"n": 10 * (i + 1)})
    execute_code = registry.get_entry("execute_code")
    stock_schema = json.dumps(execute_code.schema, sort_keys=True)
    hermes = stock("codemode")

    env = hermes.call('a = 1\nimport os\nos.environ["CM_INTEGRATION_CANARY"]\n', "cm-i1")
    imported = hermes.call("a = 1\nb = 2\nimport requests\n", "cm-i1")
    summed = hermes.call("import asyncio\nparts = await asyncio.gather(tools.cm_part_0(), tools.cm_part_1(), "
                         "tools.cm_part_2())\nsum(p['n'] for p in parts)", "cm-i1")
    declared = _names()

    assert env["result_json"] is None and _names_line(env["error"], 3), env
    assert "cm-canary-0451" not in json.dumps(env)
    assert imported["result_json"] is None and _names_line(imported["error"], 3) and "requests" in imported["error"]
    assert (summed["error"], json.loads(summed["result_json"])) == (None, 60)
    assert registry.get_entry("execute_code") is execute_code
    assert json.dumps(execute_code.schema, sort_keys=True) == stock_schema
    assert {"codemode", "execute_code"} <= set(declared)

    hermes.close()
    machine2 = tmp_path / "machine2" / "codemode"
    shutil.copytree(hermes.loaded["codemode"].module.__path__[0], machine2,
                    ignore=shutil.ignore_patterns(".deps", "__pycache__", ".ruff_cache"))
    with caplog.at_level(logging.WARNING):
        bare = stock("codemode", dirs={"codemode": machine2})
    rc, doctor = bare.cli("codemode", "doctor")

    assert bare.loaded["codemode"].error is None and registry.get_entry("codemode") is None
    assert "codemode" not in _names()
    assert any("scripts/codemode-deps.sh hermes" in r.getMessage() for r in caplog.records)
    # every advertised install or repair runs the managed installer, never raw pip
    assert rc == 1 and "scripts/codemode-deps.sh hermes" in doctor and "deps.py install" in doctor
    assert "pip install" not in doctor


def _session_family(fake_tools) -> list[str]:
    """Registers the session's tool families; returns the registry names the MCP handlers ran under."""
    from tools.mcp_tool_schema import mcp_prefixed_tool_name

    fake_tools.add("cm_schema_tool", lambda args: {"count": 2, "items": ["a", "b"]})
    ran: list[str] = []
    for server, tools in (("github", ("list_runs", "get_run")), ("linear", ("list_issues",))):
        for tool in tools:
            name = mcp_prefixed_tool_name(server, tool)  # mcp__github__list_runs, as stock registers it
            fake_tools.registry.register(name=name, toolset="mcp-" + server,
                                         schema={"name": name, "description": "MCP " + tool,
                                                 "parameters": {"type": "object", "properties": {}}},
                                         handler=lambda args, _n=name, **kw: ran.append(_n) or json.dumps(
                                             {"runs": [{"id": "run-7"}]}))
            fake_tools.names.append(name)
    for i in range(max(0, 120 - len(registry.get_all_entries()))):
        fake_tools.add("cm_more_%03d" % i, lambda args: {"i": 1}, description="Catalog tool %d. %s" % (i, FILLER))
    return ran


def test_REQ_006__typed_sdk_over_every_tool_family(stock, fake_tools, project):
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    (project / "notes.txt").write_text("hello from the project\n")
    mcp_ran = _session_family(fake_tools)
    hermes = stock("codemode")
    # arrives after the description was built (an MCP server connecting mid-session)
    fake_tools.add("zz_quokka_ledger", lambda args: {"ok": True}, description="Balances quokkaledger accounts.")
    commands: list[str] = []
    PluginContext(PluginManifest(name="mbfake", key="mbfake"), hermes.manager).register_command(
        "mb-status", lambda raw_args="": commands.append(raw_args) or "bank ok")
    hermes.module().register_result_schema("cm_schema_tool", RESULT_SCHEMA)
    description = hermes.tool_entry().schema["description"]

    every = json.loads(hermes.call("ALL_TOOLS", "cm-i6")["result_json"])
    found = json.loads(hermes.call('search_tools("quokkaledger")', "cm-i6")["result_json"])
    typed = json.loads(hermes.call('describe_tool("tools.cm_schema_tool")', "cm-i6")["result_json"])
    mixed = hermes.call('a = await tools.read_file(path="notes.txt")\nb = await mcp.github.list_runs()\n'
                        'c = await commands.mb_status("--brief")\nd = await tools.cm_schema_tool()\n'
                        '["hello from the project" in a["content"], b["runs"][0]["id"], c, d["count"]]', "cm-i6")
    before = len(fake_tools.calls)
    misspelled = hermes.call("a = await tools.cm_schema_tool()\nb = await tools.raed_file(path='x')\n", "cm-i6")
    dispatched = len(fake_tools.calls) - before
    direct = hermes.call('await tools.clarify(question="ok?")', "cm-i6")

    assert len(registry.get_all_entries()) >= 120 and len(description) // 4 <= 3000
    assert {"tools.read_file", "mcp.github.list_runs", "mcp.linear.list_issues", "commands.mb_status"} <= set(every)
    assert "tools.terminal" in every and "tools.clarify" not in every  # AGR-026: shell tools are in the SDK
    assert "tools.zz_quokka_ledger" not in description
    assert found[0] == "tools.zz_quokka_ledger"
    assert "count: int" in typed and "items: list[str]" in typed
    assert (mixed["error"], json.loads(mixed["result_json"])) == (None, [True, "run-7", "bank ok", 2])
    assert commands == ["--brief"] and mcp_ran == ["mcp__github__list_runs"]
    assert "raed_file" in misspelled["error"] and _names_line(misspelled["error"], 2) and dispatched == 0
    assert "call it directly" in direct["error"]


def test_REQ_011__parallel_calls_keep_hooks_and_approvals(stock, project, monkeypatch):
    for name in ("HERMES_INTERACTIVE", "HERMES_EXEC_ASK", "HERMES_GATEWAY_SESSION", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    paths = []
    for i in range(20):
        (project / ("f%02d.txt" % i)).write_text("file %d\n" % i)
        paths.append(str(project / ("f%02d.txt" % i)))
    same = project / "same.txt"
    same.write_text("alpha beta\n")
    marked = project / "marked.txt"
    seen = {"lock": threading.Lock(), "active": 0, "peak": 0}
    hermes = stock("codemode")
    _instrument(monkeypatch, "read_file", 0.3, seen)
    _instrument(monkeypatch, "patch", 0.3, seen)
    logged: list[tuple[str, str]] = []
    hermes.add_hook("pre_tool_call", lambda tool_name, args, session_id="", **kw: logged.append((tool_name, session_id)))

    def ask(tool_name, args, **kw):
        if tool_name == "write_file" and str(args.get("path", "")).endswith("marked.txt"):
            time.sleep(2.0)  # the human takes their time; the gate then denies (nobody can answer here)
            return {"action": "approve", "message": "the marked write needs the user"}
        return None

    hermes.add_hook("pre_tool_call", ask)
    reads = ", ".join("tools.read_file(path=%r)" % p for p in paths)
    code = ("# codemode: seconds=1\nimport asyncio\nres = await asyncio.gather(%s, "
            "tools.patch(path=%r, old_string='alpha', new_string='ALPHA'), "
            "tools.patch(path=%r, old_string='beta', new_string='BETA'))\n"
            "try:\n    await tools.write_file(path=%r, content='x')\n    denied = None\n"
            "except Exception as exc:\n    denied = str(exc)\n[len(res), denied]" % (reads, str(same), str(same), str(marked)))

    out = hermes.call(code, "cm-i11")

    assert out["error"] is None, out
    count, denied = json.loads(out["result_json"])
    assert count == 22 and denied and "write_file failed" in denied
    assert 1 < seen["peak"] <= 8
    (a_start, a_end), (b_start, b_end) = sorted(seen["patch"])
    assert a_end <= b_start
    assert same.read_text() == "ALPHA BETA\n" and not marked.exists()
    nested = [(n, s) for n, s in logged if n != "codemode"]
    assert sorted(n for n, _ in nested) == ["patch"] * 2 + ["read_file"] * 20 + ["write_file"]
    assert {s for _, s in nested} == {"cm-i11"}


def test_REQ_014__only_results_and_error_logs_reach_the_context(stock, fake_tools, project, isolated_home):
    paths = []
    for i in range(50):
        path = project / ("big%02d.txt" % i)
        path.write_text("".join("RAWFILE-%02d line %04d %s\n" % (i, n, "z" * 60) for n in range(150)))
        paths.append(str(path))
    fake_tools.add("cm_secret", lambda args: {"token": TOKEN})
    fake_tools.add("cm_big", lambda args: {"text": "b" * 12000})
    hermes = stock("compaction", "codemode")
    code = ("import asyncio\npages = await asyncio.gather(%s)\nbig = await tools.cm_big()\n"
            "token = (await tools.cm_secret())['token']\n"
            "for i in range(1500):\n    print('log line', i, 'w' * 70)\n"
            "sizes = [len(p['content']) for p in pages]\nbig_len = len(big['text'])\n"
            "{'sizes': sizes, 'big': big_len, 'token': token, 'blob': {'k%%d' %% i: 'v' * 100 for i in range(20000)}}"
            % ", ".join("tools.read_file(path=%r)" % p for p in paths))

    first = hermes.call(code, "cm-i14")
    second = hermes.call("[len(sizes), big_len]", "cm-i14")

    text = json.dumps(first)
    assert first["error"] is None, first["error"]
    assert len(first["result_json"]) // 4 <= 10_000 and len(first["logs"]) // 4 <= 2_000
    assert "\n" not in first["metrics"] and first["metrics"].startswith("calls 52 ")
    assert "RAWFILE-" not in text and TOKEN not in text
    folder = isolated_home / "cache" / "recall-spill" / "cm-i14"
    spilled = [str(p) for p in first["spill_paths"]]
    assert len(spilled) == 2 and all(p.startswith(str(folder)) for p in spilled)
    for path in spilled:
        body = open(path).read()
        assert TOKEN not in body and (len(body) > 100_000)
    assert second["error"] is None, second
    assert json.loads(second["result_json"]) == [50, 12000]
