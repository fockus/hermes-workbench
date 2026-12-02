"""Integration scenario 6 of compaction-quality: watchdog and checkpoints (REQ-019, 020, 021).

The real ``keep-going`` plugin, loaded the way Hermes loads it, registers on a host shaped like
Hermes's PluginContext; hooks fire in Hermes's order. Fakes: the clock, the Hermes config read of
``agent.run_budget_seconds``, the kanban tool dispatch, and the handoff script (a real script in a
temp folder). Nothing touches the live Hermes or ``~/.hermes``.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "keep-going"
HOUR = 3600.0


class Host:
    def __init__(self, settings):
        self.hooks, self.injected, self.settings, self.cwd = {}, [], settings, ""

    def register_hook(self, name, callback, **kwargs):
        self.hooks.setdefault(name, []).append(callback)

    def inject_message(self, content, role="user", **kwargs):
        self.injected.append(content)
        return True

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def session_cwd(self):
        return self.cwd

    def fire(self, name, **kwargs):
        return [r for r in (cb(**kwargs) for cb in self.hooks.get(name, [])) if r is not None]


@pytest.fixture
def run(monkeypatch, tmp_path):
    """A wired keep-going on a 12-hour budget; ``run.clock[0]`` is the time, ``run.kanban`` the blocks."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))  # before the plugin loads: never the real one
    name = "hermes_plugins.keep_going_int"
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN_DIR)])
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, plugin)
    spec.loader.exec_module(plugin)
    clock, kanban = [0.0], []
    monkeypatch.setattr(plugin, "_now", lambda: clock[0])
    monkeypatch.setattr(plugin, "_run_budget_seconds", lambda: 12 * HOUR)
    monkeypatch.setattr(plugin, "_dispatch_tool", lambda tool, args: kanban.append((tool, args)) or "{}")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "card-7")
    script = tmp_path / "mb-handoff.sh"
    script.write_text('#!/usr/bin/env bash\necho "$*" >> "%s"\n' % (tmp_path / "handoffs"))
    host = Host({"watchdog": {"enabled": True, "handoff_script": str(script)}})
    host.cwd = str(tmp_path)
    plugin.register(host)
    host.clock, host.kanban, host.handoffs = clock, kanban, tmp_path / "handoffs"
    return host


def turn(host, tool, args, result, minutes=10, session="int-run"):
    host.clock[0] += minutes * 60
    host.fire("post_tool_call", tool_name=tool, args=args, session_id=session, result=result)
    host.fire("pre_api_request", session_id=session, api_call_count=2)


def start(host, text, session="int-run"):
    host.fire("pre_llm_call", session_id=session, user_message=text)
    host.fire("pre_api_request", session_id=session, api_call_count=1)


def end_turn(host, session="int-run"):
    host.fire("post_llm_call", session_id=session, assistant_response="Run ends here.")


def test_REQ_019__watchdog_and_checkpoints(run):
    start(run, "port the parser")
    for i in range(66):  # steady edits: progress every turn, never stuck, until the run winds down at 80 %
        turn(run, "write_file", {"path": "src/p%d.py" % i}, json.dumps({"success": True}))
        refused = run.fire("pre_tool_call", tool_name="terminal", args={}, session_id="int-run")
        if refused:
            break
    assert "checkpoint" in refused[0]["message"] and run.clock[0] < 0.8 * 12 * HOUR + 600, "its next tool call"
    end_turn(run)

    assert run.handoffs.read_text().split() == ["--actualize"], "80 % of 12 h wrote one Memory Bank handoff"
    assert len(run.injected) == 1 and run.injected[0].startswith("[keep-going]"), "the task continues in a new run"

    start(run, run.injected[0])
    failing = json.dumps({"output": "FAIL: test_parse_nested", "exit_code": 1})
    for _ in range(9):  # the first failing result is new; then 8 turns of the same result
        turn(run, "terminal", {"command": "pytest"}, failing, minutes=2)
    (block,) = run.fire("pre_tool_call", tool_name="terminal", args={}, session_id="int-run")
    assert block["action"] == "block" and "FAIL: test_parse_nested" in block["message"]
    assert [(tool, args["kind"]) for tool, args in run.kanban] == [("kanban_block", "needs_input")]
    assert "FAIL: test_parse_nested" in run.kanban[0][1]["reason"]


def test_REQ_019__watchdog_and_checkpoints_24_hours_in_total_stop_with_state(run):
    start(run, "migrate the database")
    for i in range(100):
        turn(run, "write_file", {"path": "db/m%d.py" % i}, json.dumps({"success": True}), minutes=15)
        end_turn(run)
        if run.injected:
            start(run, run.injected.pop())  # each checkpoint continues the same task in a new run
        if run.fire("pre_tool_call", tool_name="terminal", args={}, session_id="int-run"):
            break

    assert 24 * HOUR <= run.clock[0] <= 24 * HOUR + 15 * 60, "stopped at 24 hours in total, not per run"
    (block,) = run.fire("pre_tool_call", tool_name="terminal", args={}, session_id="int-run")
    assert "24.0 h in total" in block["message"] and "Last progress at turn" in block["message"], "the task state"
