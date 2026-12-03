"""code-mode end to end (spec Task 17, scenarios 1-8): the stock PluginManager loads the plugin as
``hermes_plugins.codemode`` and runs its ``register(ctx)`` (cm_stock.py), a real ``AIAgent`` turn makes the
codemode calls a scripted model asks for (cm_e2e_agent.py), and ``hermes codemode`` runs through Hermes' own
CLI attachment. External boundaries only: the model, an issue tracker and tool servers behind fake tools,
the human answering an approval, and a patched temporary copy of the Hermes files. Scenario 6's only-mode
and fallback assertions wait on Task 18 (AGR-049).
"""

import argparse
import contextlib
import importlib
import io
import json
import logging
import re
import shutil

import cm_e2e_agent as e2e
import cm_phase2_world as world
import pytest
from cm_stock import StockHermes
from tools.registry import registry

TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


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


def _module(hermes, name: str):
    return importlib.import_module(hermes.module().__name__ + "." + name)


def _line(error: str, line: int) -> bool:
    return re.search(r"(main\.py:|line )%d\b" % line, error or "") is not None


def test_REQ_001__sandboxed_codemode_tool(stock, fake_tools, project, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("CM_E2E_CANARY", "cm-canary-7719")
    for i in range(2):
        fake_tools.add("cm_e2e_part_%d" % i, lambda args, i=i: {"n": 10 * (i + 1)})
    execute_code = registry.get_entry("execute_code")
    hermes = stock("codemode")
    agent = e2e.agent(tmp_path / "agent-home", ["file", "codemode", "cm-fake", execute_code.toolset])

    env, imported, summed = e2e.turn(agent, [
        e2e.code('a = 1\nimport os\nos.environ["CM_E2E_CANARY"]\n'),
        e2e.code("a = 1\nb = 2\nimport requests\n"),
        e2e.code("import asyncio\nparts = await asyncio.gather(tools.cm_e2e_part_0(), tools.cm_e2e_part_1())\n"
                 "sum(p['n'] for p in parts)")])

    assert env["result_json"] is None and _line(env["error"], 3) and "cm-canary-7719" not in json.dumps(env)
    assert imported["result_json"] is None and _line(imported["error"], 3) and "requests" in imported["error"]
    assert (summed["error"], json.loads(summed["result_json"])) == (None, 30)
    assert {"codemode", "execute_code"} <= agent.valid_tool_names
    assert registry.get_entry("execute_code") is execute_code

    hermes.close()
    machine2 = tmp_path / "machine2" / "codemode"
    shutil.copytree(hermes.loaded["codemode"].module.__path__[0], machine2,
                    ignore=shutil.ignore_patterns(".deps", "__pycache__", ".ruff_cache"))
    with caplog.at_level(logging.WARNING):
        bare = stock("codemode", dirs={"codemode": machine2})
    rc, doctor = bare.cli("codemode", "doctor")

    assert registry.get_entry("codemode") is None
    assert rc == 1 and "scripts/codemode-deps.sh hermes" in doctor


def test_REQ_006__typed_sdk_over_every_tool_family(stock, fake_tools, project, tmp_path):
    from tools.mcp_tool_schema import mcp_prefixed_tool_name

    (project / "notes.txt").write_text("hello from the project\n")
    name = mcp_prefixed_tool_name("github", "list_runs")
    fake_tools.registry.register(name=name, toolset="mcp-github", handler=lambda args, **kw: json.dumps(
        {"runs": [{"id": "run-7"}]}), schema={"name": name, "description": "MCP list_runs",
                                              "parameters": {"type": "object", "properties": {}}})
    fake_tools.names.append(name)
    hermes = stock("codemode")
    agent = e2e.agent(tmp_path / "agent-home", ["file", "codemode", "mcp-github", "clarify"])

    mixed, misspelled, direct = e2e.turn(agent, [
        e2e.code(('a = await tools.read_file(path=%r)\nb = await mcp.github.list_runs()\n'
                  '["hello from the project" in a["content"], b["runs"][0]["id"], "tools.read_file" in ALL_TOOLS]')
                 % str(project / "notes.txt")),
        e2e.code("a = 1\nb = await tools.raed_file(path='x')\n"),
        e2e.code('await tools.clarify(question="ok?")')])

    assert (mixed["error"], json.loads(mixed["result_json"])) == (None, [True, "run-7", True])
    assert "raed_file" in misspelled["error"] and _line(misspelled["error"], 2)
    assert "call it directly" in direct["error"]
    assert "tools.read_file" in hermes.tool_entry().schema["description"]


def test_REQ_011__parallel_calls_keep_hooks_and_approvals(stock, project, tmp_path):
    for i in range(20):
        (project / ("f%02d.txt" % i)).write_text("line %d\n" % i)
    (project / "target.txt").write_text("alpha beta\n")
    hermes = stock("codemode")
    seen: list[str] = []
    hermes.add_hook("pre_tool_call", lambda tool_name="", **kw: seen.append(tool_name))
    agent = e2e.agent(tmp_path / "agent-home", ["file", "codemode"])
    script = ("import asyncio\nreads = await asyncio.gather(*[tools.read_file(path=%r + '/f%%02d.txt' %% i) "
              "for i in range(20)])\n"
              "await asyncio.gather(tools.patch(path=%r, old_string='alpha', new_string='ALPHA'),\n"
              "                     tools.patch(path=%r, old_string='beta', new_string='BETA'))\n"
              "len(reads)") % (str(project), str(project / "target.txt"), str(project / "target.txt"))

    (out,) = e2e.turn(agent, [e2e.code(script)])

    assert (out["error"], json.loads(out["result_json"])) == (None, 20)
    assert seen.count("read_file") == 20 and seen.count("patch") == 2 and "codemode" in seen
    assert (project / "target.txt").read_text() == "ALPHA BETA\n"  # the two patches of one file never raced


def test_REQ_014__only_results_and_error_logs_reach_the_context(stock, fake_tools, project, tmp_path):
    fake_tools.add("cm_e2e_secret", lambda args: {"token": TOKEN})
    stock("codemode")
    agent = e2e.agent(tmp_path / "agent-home", ["codemode", "cm-fake"])
    script = ("s = await tools.cm_e2e_secret()\nfor i in range(3000):\n    print('log line %d ' % i + 'x' * 40)\n"
              "big = {'k%d' % i: 'v' * 200 + ' ' + s['token'] for i in range(5000)}\nkept = len(big)\nbig")

    first, second = e2e.turn(agent, [e2e.code(script), e2e.code("kept + 1")])

    assert first["error"] is None, first["error"]
    assert len(first["result_json"]) // 4 <= 10_000 and len(first["logs"]) // 4 <= 2_000
    assert TOKEN not in json.dumps(first)
    assert first["metrics"].startswith("calls 1 ")
    assert (second["error"], json.loads(second["result_json"])) == (None, 5001)


def test_REQ_018__limits_and_a_refused_approval(stock, fake_tools, project, tmp_path, monkeypatch):
    from tools.terminal_tool import set_approval_callback

    fake_tools.add("cm_p2_echo", lambda args: {"i": args.get("i")}, {"i": {"type": "integer"}}, required=["i"])
    world.manual_approvals(monkeypatch)
    hermes = stock("codemode")
    folders, commands, user, code, asked = world.refusal_case(tmp_path)
    agent = e2e.agent(tmp_path / "agent-home", ["terminal", "codemode", "cm-fake"])
    set_approval_callback(user)
    try:
        calls, loop, refused = e2e.turn(agent, [e2e.code(world.LOOP_150), e2e.code(world.BUSY), e2e.code(code)])
    finally:
        set_approval_callback(None)

    assert "call limit reached: 100 nested calls ran" in calls["error"] and "Split the task" in calls["error"]
    assert "time limit reached" in loop["error"]
    assert asked == commands[:2] and not folders[0].exists() and folders[1].exists() and folders[2].exists()
    assert "the user refused tools.terminal" in refused["error"] and "ask the user" in refused["error"]
    assert hermes.tool_entry() is not None


def test_REQ_020__on_mode_exposure_map_and_only_through_the_patch(stock, isolated_home, tmp_path, monkeypatch):
    world.write_settings(isolated_home, {"exposure": {"web_extract": "code"}})
    root = world.hermes_copy(tmp_path / "hermes-copy")  # reads the repo patcher: before the stock loader
    hermes = stock("codemode")
    agent = e2e.agent(tmp_path / "agent-home", ["file", "terminal", "codemode"])
    sections = [s for s in hermes.sections(agent.session_id) if "## Code mode" in s]
    (bulk,) = e2e.turn(agent, [e2e.code(
        'r = await bulk([{"id": "a"}], lambda it, key: None, lambda it: "applied", lambda it: it["id"])\n'
        'r["confirmed"]')])
    rc, doctor = hermes.cli("codemode", "doctor")
    live = world.digest(world.hermes_checkout())
    monkeypatch.setattr(_module(hermes, "patcher"), "checkout", lambda: root)
    first, second = hermes.cli("codemode", "patch"), hermes.cli("codemode", "patch")
    foreign = world.foreign_filter_run(root, tmp_path, "read_file")

    assert {"codemode", "read_file", "terminal"} <= agent.valid_tool_names
    assert len(sections) == 1 and "bulk(items, write, verify, key)" in sections[0]
    assert (bulk["error"], json.loads(bulk["result_json"])) == (None, ["a"])
    hook = "present" if _module(hermes, "patcher").hook_present() else "absent"
    assert rc == 0 and "web_extract" in doctor and "tool-list hook: " + hook in doctor
    assert "applied the tool-list hook" in first[1] and "already applied" in second[1]
    assert world.digest(world.hermes_checkout()) == live
    assert "read_file" not in foreign["list_a"] and "read_file" in foreign["list_b"]
    assert "read_file" not in foreign["catalog_a"] and "read_file" in foreign["catalog_b"]


def test_REQ_027__bulk_writes_without_duplicates(stock, fake_tools, tmp_path):
    tracker = world.IssueTracker()
    tracker.install(fake_tools)
    stock("codemode")
    agent = e2e.agent(tmp_path / "agent-home", ["codemode", "cm-fake"])

    first, retry = e2e.turn(agent, [e2e.code(world.BULK_SCRIPT), e2e.code(world.BULK_SCRIPT)])

    got, again = (world.bulk_outcome(json.loads(r["result_json"])) for r in (first, retry))
    assert {k: got[k] for k in world.expected_first_run()} == world.expected_first_run()
    assert world.LOST in again["confirmed"] and again["unknown"] == []
    assert tracker.writes == {i: 1 for i in world.ISSUES[:world.ISSUES.index(world.EDITED)]}


def test_REQ_029__eval_gate_and_ultracode_api(stock, fake_tools, tmp_path):
    import model_tools
    from tools.delegate_tool_toolsets import _resolve_child_toolsets

    fake_tools.add("cm_p2_echo", lambda args: {"i": args.get("i")}, {"i": {"type": "integer"}}, required=["i"])
    hermes = stock("codemode")
    eval_cli = _module(hermes, "eval.cli")
    modes: list[str] = []

    def factory(mode, session_id, cwd):
        modes.append(mode)
        made = e2e.agent(tmp_path / ("eval-%d" % len(modes)), ["file", "codemode"] if mode == "on" else ["file"],
                         session_id)
        e2e.script_model(made, [], answer="I could not do it.")  # the eval's own turn asks it once
        return made

    args = argparse.Namespace(tasks="s-line-count", repeats=3, json_path=str(tmp_path / "report.json"))
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        rc = eval_cli.run(args, agent_factory=factory, root=tmp_path / "eval-work")
    report = json.loads((tmp_path / "report.json").read_text())
    api = _module(hermes, "api").CodeModeAPI()
    agent = e2e.agent(tmp_path / "ultra-home", ["codemode", "cm-fake"])
    api.run_limits(agent.session_id, 900, 200)
    (raised,) = e2e.turn(agent, [e2e.code(world.LOOP_150)])
    parent = type("Parent", (), {"enabled_toolsets": ["file", "codemode"], "disabled_toolsets": []})()
    enabled, disabled = _resolve_child_toolsets(parent, None, "leaf")
    child = [d["function"]["name"] for d in
             model_tools.get_tool_definitions(enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=True)]

    assert sorted(modes) == sorted(["direct", "on"] * 3) and modes[0] != modes[1]
    row = report["classes"]["short"]["on"]
    assert {"accepted_rate", "fresh_input_tokens", "cached_input_tokens", "cost_per_accepted", "p50_seconds",
            "p95_seconds", "calls"} <= set(row)
    assert rc == 1 and report["gate"]["passed"] is False  # nothing accepted: the gate holds
    assert api.available() is True
    assert (raised["error"], json.loads(raised["result_json"])) == (None, "done")
    assert "codemode" in child
