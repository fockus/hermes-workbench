"""Phase 2 integration of code-mode over the real wiring (spec Tasks 14 and 16, scenarios 5-8).

The plugin is loaded by the stock PluginManager as ``hermes_plugins.codemode`` (cm_stock.py); every codemode
call goes through ``model_tools.handle_function_call``, nested calls through the real registry and the stock
approval path. External boundaries only (cm_phase2_world.py): an issue tracker behind fake tools, the human
answering an approval, the Hermes files (a patched temporary copy). Scenario 6's only-mode and fallback
assertions wait on Task 18 (AGR-049).
"""

import json
import time

import cm_phase2_world as world
import pytest
from cm_stock import StockHermes

SESSION = "cm-p2"


@pytest.fixture
def stock(monty, fake_tools, monkeypatch):
    made: list[StockHermes] = []

    def load(*plugins) -> StockHermes:
        hermes = StockHermes(monkeypatch, *plugins)
        made.append(hermes)
        return hermes

    yield load
    for hermes in reversed(made):
        hermes.close()


@pytest.fixture
def echo(fake_tools):
    fake_tools.add("cm_p2_echo", lambda args: {"i": args.get("i")}, {"i": {"type": "integer"}}, required=["i"])
    return fake_tools


def _module(hermes, name: str):
    """A submodule of the plugin as the stock loader imported it (``hermes_plugins.codemode.<name>``)."""
    import importlib

    return importlib.import_module(hermes.module().__name__ + "." + name)


def test_REQ_018__limits_and_a_refused_approval(stock, echo, monkeypatch, tmp_path):
    from tools.terminal_tool import set_approval_callback

    world.manual_approvals(monkeypatch)
    monkeypatch.chdir(tmp_path)
    hermes = stock("codemode")
    folders, commands, user, code, asked = world.refusal_case(tmp_path)

    calls = hermes.call(world.LOOP_150, SESSION)
    ran = len(echo.calls)
    start = time.monotonic()
    loop = hermes.call(world.BUSY, SESSION)
    loop_seconds = time.monotonic() - start
    set_approval_callback(user)
    try:
        refused = hermes.call(code, SESSION)
    finally:
        set_approval_callback(None)

    assert ran == 100 and "call limit reached: 100 nested calls ran" in calls["error"]
    assert "Split the task" in calls["error"]
    assert "time limit reached" in loop["error"] and "Split the task" in loop["error"] and loop_seconds < 15
    assert asked == commands[:2]  # the refusal stops the script: the third command is never asked
    assert not folders[0].exists() and folders[1].exists() and folders[2].exists()
    assert refused["result_json"] is None
    assert "the user refused tools.terminal" in refused["error"] and "ask the user" in refused["error"]


def test_REQ_020__on_mode_exposure_map_and_only_through_the_patch(stock, fake_tools, isolated_home, monkeypatch,
                                                                    tmp_path):
    import model_tools

    world.write_settings(isolated_home, {"exposure": {"web_extract": "code"}})
    config = (isolated_home / "config.yaml").read_bytes()
    root = world.hermes_copy(tmp_path / "hermes-copy")  # reads the repo patcher: before the stock loader
    hermes = stock("codemode")
    declared = [d["function"]["name"] for d in model_tools.get_tool_definitions(quiet_mode=True)]
    section = [s for s in hermes.sections(SESSION) if "## Code mode" in s]
    before = hermes.tool_entry().schema
    fake_tools.add("mcp_cm_late_ping", lambda args: {"pong": True}, description="A tool that connects mid-session.")
    after = hermes.tool_entry().schema
    rc, doctor = hermes.cli("codemode", "doctor")
    live = world.digest(world.hermes_checkout())
    monkeypatch.setattr(_module(hermes, "patcher"), "checkout", lambda: root)
    first, second = hermes.cli("codemode", "patch"), hermes.cli("codemode", "patch")
    foreign = world.foreign_filter_run(root, tmp_path, "read_file")

    # on mode: the declared tools plus codemode, and the prompt rule with bulk
    assert {"codemode", "read_file", "terminal"} <= set(declared)
    assert len(section) == 1 and "bulk(items, write, verify, key)" in section[0]
    # the exposure map is printed as the defer line; codemode never writes the configuration
    assert rc == 0 and "web_extract" in doctor and "tools.tool_search.defer" in doctor
    assert (isolated_home / "config.yaml").read_bytes() == config
    assert json.dumps(after, sort_keys=True) == json.dumps(before, sort_keys=True)  # REQ-026
    # `hermes codemode patch` on the copy: once, with a backup; the installed Hermes is untouched
    assert first[0] == 0 and "applied the tool-list hook" in first[1]
    assert second[0] == 0 and "already applied" in second[1]
    assert all((root / (rel + ".codemode-orig")).is_file() for rel in world.patch_targets())
    assert world.digest(world.hermes_checkout()) == live
    # a foreign filter hides a tool from S-A's list, catalog and tool_search, never from S-B
    assert "read_file" not in foreign["list_a"] and foreign["list_a_again"] == foreign["list_a"]
    assert "read_file" not in foreign["catalog_a"] and "read_file" in foreign["catalog_b"]
    assert "read_file" in foreign["list_b"] and "codemode" in foreign["list_b"]


def test_REQ_027__bulk_writes_without_duplicates(stock, fake_tools):
    tracker = world.IssueTracker()
    tracker.install(fake_tools)
    hermes = stock("codemode")

    first = hermes.call(world.BULK_SCRIPT, SESSION)
    retry = hermes.call(world.BULK_SCRIPT, SESSION)

    assert first["error"] is None and retry["error"] is None, (first["error"], retry["error"])
    got, again = (world.bulk_outcome(json.loads(r["result_json"])) for r in (first, retry))
    placed = sorted(i for cat in ("confirmed", "verify_failed", "unknown", "not_processed") for i in got[cat])
    assert placed == world.ISSUES
    assert {k: got[k] for k in world.expected_first_run()} == world.expected_first_run()
    assert got["journal"] > 0
    assert world.LOST in again["confirmed"] and again["unknown"] == []
    assert tracker.writes == {i: 1 for i in world.ISSUES[:world.ISSUES.index(world.EDITED)]}
    assert len(set(tracker.retry_keys.values())) == len(tracker.retry_keys)


def test_REQ_029__eval_gate_and_ultracode_api(stock, echo):
    import model_tools
    from tools.delegate_tool_toolsets import _resolve_child_toolsets

    hermes = stock("codemode")
    evaluation = _module(hermes, "eval")
    report = evaluation.run_eval([{"id": "t-short", "class": "short"}, {"id": "t-bulk", "class": "bulk_read"}],
                                 _runner(input_share=0.5), repeats=3)
    thin = evaluation.run_eval([{"id": "t-short", "class": "short"}, {"id": "t-bulk", "class": "bulk_read"}],
                               _runner(input_share=0.9), repeats=3)
    rc, unknown = hermes.cli("codemode", "eval", "--tasks", "no-such-task")
    api = _module(hermes, "api").CodeModeAPI()
    available = api.available()
    api.run_limits("cm-p2-ultra", 900, 200)
    raised = hermes.call(world.LOOP_150, "cm-p2-ultra")
    other = hermes.call(world.LOOP_150, "cm-p2-plain")
    parent = type("Parent", (), {"enabled_toolsets": ["file", "codemode"], "disabled_toolsets": []})()
    enabled, disabled = _resolve_child_toolsets(parent, None, "leaf")
    child = [d["function"]["name"] for d in
             model_tools.get_tool_definitions(enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=True)]

    for cls in ("short", "bulk_read"):
        for mode in ("direct", "on"):
            row = report["classes"][cls][mode]
            assert {"accepted_rate", "fresh_input_tokens", "cached_input_tokens", "cost_per_accepted",
                    "p50_seconds", "p95_seconds", "calls"} <= set(row)
    assert evaluation.rollout_gate(report).passed is True and evaluation.rollout_gate(thin).passed is False
    assert rc == 2 and "unknown eval task no-such-task" in unknown  # refused before any model call
    assert available is True
    assert (raised["error"], json.loads(raised["result_json"])) == (None, "done")
    assert "call limit" in other["error"]
    assert "codemode" in child


def _runner(input_share: float):
    """A paired run whose on mode reads ``input_share`` of direct's input tokens at the same accepted rate."""

    def runner(task: dict, mode: str) -> dict:
        tokens = 10000 if mode == "direct" else int(10000 * input_share)
        return {"accepted": True, "fresh_tokens": tokens, "cached_tokens": 0, "cost": 0.01, "seconds": 1.0,
                "calls": 2}

    return runner
