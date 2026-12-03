"""A session whose tools changed (REQ-026, REQ-017; Astra review round 2, majors repl.py:198,
imports.py:70/93/104/122, minor imports.py:38).

Tools only added: the REPL is reloaded with the new SDK and keeps its variables. Every name a
script saved still reaches its own tool, so nothing is tracked. A name removed or retargeted (two
registry names that normalise alike): a fresh REPL replaces it with a warning, so no saved name can
reach a stale or another tool; ty refuses an old name before any nested call. SDK imports must be
straight-line top-level statements, so the suspensions they take are known before the script runs.
Real Monty; the tool side is a dispatcher answering every call.
"""

from types import SimpleNamespace

import pytest

NO_ARGS = {"type": "object", "properties": {}, "required": []}
ECHO = {"type": "object", "properties": {"i": {"type": "integer"}}, "required": ["i"]}


def entry(name: str, toolset: str = "cm-fake", params: dict = NO_ARGS, description: str = "") -> SimpleNamespace:
    return SimpleNamespace(name=name, toolset=toolset,
                           schema={"description": description or "Tool %s." % name, "parameters": params})


@pytest.fixture
def session(monty):
    from codemode import executor as ex
    from codemode import sdk

    entries = [entry("cm_echo", params=ECHO), entry("mcp_gh_runs", "mcp-gh")]
    dispatched: list = []

    def answer(calls):
        dispatched.extend((c.name, c.tool.target if c.tool else None) for c in calls)
        return [{"fresh": 26, "name": c.name} for c in calls]

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(entries, {}, {}))
    yield SimpleNamespace(entries=entries, dispatched=dispatched, executor=runner,
                          run=lambda code: runner.run("s-renew", code, answer))
    runner.close()


def test_an_added_tool_is_callable_and_variables_survive(session):
    session.run("kept = 41\ndef inc(v):\n    return v + 1\necho = tools.cm_echo")
    session.entries.append(entry("mcp_linear_new_tool", "mcp-linear"))

    out = session.run('r = await mcp.linear.new_tool()\ne = await echo(i=1)\n[inc(kept), r["fresh"], e["name"]]')
    found = session.run('search_tools("new_tool")')

    assert (out.error, out.value, out.warnings) == (None, [42, 26, "tools.cm_echo"], [])
    assert found.value == ["mcp.linear.new_tool"]


def test_a_removed_tool_renews_the_repl_with_a_warning(session):
    session.run("kept = 41\necho = tools.cm_echo")
    session.entries[:] = [e for e in session.entries if e.name != "cm_echo"]
    session.dispatched.clear()

    out = session.run("1")
    stale = session.run("await echo(i=1)")

    assert out.value == 1 and any("tools.cm_echo" in w and "fresh REPL" in w for w in out.warnings)
    assert stale.error and stale.calls == [] and session.dispatched == []


IMPORTS = {
    "import tools": 'import tools\n(await tools.cm_added())["name"]',
    "import mcp.<old>": 'import mcp.gh\n(await mcp.gh.runs())["name"]',
    "from mcp.<new> import": 'from mcp.late import ping\n(await ping())["name"]',
    "spaced": 'import mcp . gh as g\n(await g.runs())["name"]',
    "continued": 'from mcp \\\n    .gh import runs\n(await runs())["name"]',
}


def test_every_import_style_binds_the_current_sdk_after_a_reload(session):
    session.run("kept = 5")
    session.entries.extend([entry("mcp_late_ping", "mcp-late"), entry("cm_added")])

    after = {k: session.run(code) for k, code in IMPORTS.items()}
    typo = session.run("import tools\nawait tools.cm_ehco(i=1)")

    assert {k: (o.error, o.value) for k, o in after.items()} == {
        k: (None, n) for k, n in zip(IMPORTS, ["tools.cm_added", "mcp.gh.runs", "mcp.late.ping", "mcp.gh.runs",
                                               "mcp.gh.runs"])}
    assert "Module `tools` has no member `cm_ehco`" in typo.error and "codemode_sdk" not in typo.error
    assert session.run("kept").value == 5


def test_a_saved_name_never_dispatches_to_a_retargeted_tool(session):
    session.entries[:] = [entry("cm_dup", description="Same.")]
    session.run("f = tools.cm_dup\ng = f\ndef later():\n    return f")
    session.dispatched.clear()
    session.entries.append(entry("cm-dup", description="Same."))  # now owns tools.cm_dup (sorted first)

    via_alias = session.run("await f()")
    via_copy = session.run("await g()")
    via_function = session.run("await later()()")

    assert session.dispatched == []
    assert all(o.error and o.calls == [] for o in (via_alias, via_copy, via_function))


def test_a_parameter_named_like_an_earlier_alias_is_an_ordinary_name(session):
    session.run("echo = tools.cm_echo")
    session.entries.append(entry("cm_added"))

    out = session.run("def h(echo):\n    return echo * 2\nh(21)")

    assert (out.error, out.value) == (None, 42)


def test_a_tool_whose_name_looks_like_a_generation_prefix_keeps_its_name(session):
    session.run("kept = 1")
    session.entries.append(entry("codemode_sdk3_fetch"))  # an addition: the reloaded REPL is generation 1

    out = session.run('(await tools.codemode_sdk3_fetch())["name"]')

    assert (out.error, out.value) == (None, "tools.codemode_sdk3_fetch")


def test_unusual_source_layouts_reach_monty_without_a_host_exception(session):
    session.run("kept = 1")
    session.entries.append(entry("cm_added"))

    carriage = session.run('x = 1\rimport tools\r(await tools.cm_added())["name"]')
    normalised = session.run('import ｔｏｏｌｓ as t\n(await t.cm_added())["name"]')  # NFKC folds to tools

    assert (carriage.error, carriage.value) == (None, "tools.cm_added")
    # a controlled diagnostic with its position (Monty's view of the folded name), never a host exception
    assert normalised.calls in ([], ["tools.cm_added"]) and (normalised.error is None or "main.py:" in normalised.error)


@pytest.mark.parametrize("code", [
    "for i in range(3):\n    import tools\n    await tools.cm_echo(i=i)",
    "def load():\n    import tools\n    return tools\nawait load().cm_echo(i=1)",
    "if True:\n    from tools import cm_echo\nawait cm_echo(i=1)",
])
def test_an_sdk_import_that_is_not_a_top_level_statement_is_refused_before_any_call(session, code):
    out = session.run(code)

    assert out.calls == [] and session.dispatched == []
    assert "top level" in out.error and "line" in out.error


def test_a_failed_reload_falls_back_to_a_fresh_repl_with_a_warning(session):
    import os
    import signal

    session.run("kept = 41")
    os.kill(session.executor._sessions["s-renew"].repl.pid, signal.SIGTERM)  # the worker dies: no dump
    session.entries.append(entry("cm_added"))

    out = session.run('r = await tools.cm_added()\nr["fresh"]')
    lost = session.run("kept")

    assert (out.error, out.value) == (None, 26) and any("fresh REPL" in w for w in out.warnings)
    assert "kept" in lost.error


PAIR = {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "required": ["a", "b"]}
PAIR_REORDERED = {"type": "object", "properties": {"b": {"type": "string"}, "a": {"type": "integer"}},
                  "required": ["a", "b"]}


def test_reload_saved_callable_across_reordered_parameters_is_never_dispatched_with_swapped_arguments(monty):
    from codemode import executor as ex
    from codemode import sdk

    entries, sent = [entry("cm_pair", params=PAIR)], []

    def answer(calls):
        sent.extend(c.tool.arguments(c.args, c.kwargs) for c in calls if c.tool)
        return [{"ok": 1} for _ in calls]

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(entries, {}, {}))
    try:
        runner.run("s-pair", "p = tools.cm_pair", answer)
        entries[:] = [entry("cm_pair", params=PAIR_REORDERED), entry("cm_added")]
        out = runner.run("s-pair", 'await p(1, "x")', answer)
    finally:
        runner.close()

    assert {"a": "x", "b": 1} not in sent and sent == []
    assert out.error and any("tools.cm_pair" in w and "fresh REPL" in w for w in out.warnings)


def test_reload_dotted_import_at_the_budget_boundary_never_runs_out_after_a_call(session, monkeypatch):
    from codemode import executor as ex

    monkeypatch.setattr(ex, "SUSPENSION_BUDGET", 40)
    session.executor._sessions.clear()
    session.run("kept = 1")
    session.entries.append(entry("cm_added"))
    session.run("kept")  # reloaded: generation 1
    repl = session.executor._sessions["s-renew"].repl
    code = "# codemode: calls=2\nimport mcp.gh\nawait mcp.gh.runs()\nawait tools.cm_echo(i=1)\n1"
    repl.used = repl.budget - 5  # exactly what the script is reserved: 2 per call + 1 per SDK import
    session.dispatched.clear()

    out = session.run(code)

    assert repl.generation == 1 and (out.error, out.value) == (None, 1)
    assert session.dispatched == [("mcp.gh.runs", "mcp_gh_runs"), ("tools.cm_echo", "cm_echo")]
