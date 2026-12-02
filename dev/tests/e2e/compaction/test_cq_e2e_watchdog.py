"""End-to-end scenario 6 of compaction-quality: watchdog and checkpoints through a real in-process Hermes.

Hermes's plugin manager loads ``keep-going`` from a private ``HERMES_HOME`` whose config enables the
watchdog (``plugins.entries.keep-going.settings.watchdog``, stuck after 8 turns or 60 minutes without
progress) and sets a 12-hour ``agent.run_budget_seconds``. Real agents run real file and terminal tools; the hooks fire from Hermes's
own turn loop, and the continuation goes through ``ctx.inject_message`` into the REPL's input queue.
Fakes: the main model (a local endpoint), the clock the watchdog reads (each model request takes
``minutes``), the kanban tool dispatch, and the REPL (its pending-input queue only). The handoff script
is a real script in a temp folder.
"""
import queue
from types import SimpleNamespace

import pytest
from cq_e2e_host import hermes_home, loaded_module, new_agent, scripted
from cq_fake_provider import FakeProvider

HOUR = 3600.0
FAILING = "python3 -c \"print('FAIL: test_parse_nested'); raise SystemExit(1)\""


@pytest.fixture
def host(monkeypatch, tmp_path):
    """A private Hermes with the watchdog on; ``host.clock[0]`` is the time, ``host.kanban`` the blocks."""
    import hermes_cli.plugins as host_plugins

    script = tmp_path / "mb-handoff.sh"
    script.write_text('#!/usr/bin/env bash\necho "$MB_SESSION_ID $*" >> "%s"\n' % (tmp_path / "handoffs"))
    hermes_home(monkeypatch, tmp_path, config="agent:\n  run_budget_seconds: %d\n" % (12 * HOUR),
                plugin_entries="    keep-going:\n      settings:\n        watchdog:\n          enabled: true\n"
                               "          stuck_seconds: 3600\n          handoff_script: %s\n" % script)
    plugin = loaded_module("keep-going")  # the module Hermes loaded
    clock, kanban, repl = [0.0], [], SimpleNamespace(_agent_running=False, _pending_input=queue.Queue())
    monkeypatch.setattr(plugin, "_now", lambda: clock[0])
    monkeypatch.setattr(plugin, "_dispatch_tool", lambda tool, args: kanban.append((tool, args)) or "{}")
    monkeypatch.setattr(host_plugins.get_plugin_manager(), "_cli_ref", repl)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "card-7")
    yield SimpleNamespace(clock=clock, kanban=kanban, repl=repl, handoffs=tmp_path / "handoffs", work=tmp_path)
    host_plugins._reset_plugin_managers_for_tests()


def ticking(host, minutes, steps):
    """``scripted(steps)`` where each model request advances the clock by ``minutes``."""
    policy = scripted(steps)

    def tick(messages):
        host.clock[0] += minutes * 60
        return policy(messages)
    return tick


def writes(host, count, tag):
    return [{"tool": "write_file", "args": {"path": str(host.work / "src" / ("%s%d.py" % (tag, i))),
                                            "content": "step = %d\n" % i}} for i in range(count)]


def until_stopped(step, limit=15):
    """``step`` per request until a tool result carries the watchdog's stop or its checkpoint wind-down (a
    model that follows the instruction to call no more tools), then the turn ends."""
    def act(messages):
        start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0)
        tools = [m for m in messages[start:] if m.get("role") == "tool"]  # this run's own results
        last = str(tools[-1]["content"]) if tools else ""
        return {"content": "Stopped by the watchdog."} if "watchdog:" in last or "checkpoint was reached" in last \
            else step
    return [act] * limit


def tool_texts(messages):
    return [str(m.get("content")) for m in messages if m.get("role") == "tool"]


def test_REQ_019__watchdog_and_checkpoints(host):
    with FakeProvider(scripted([])) as provider:
        agent = new_agent(provider, "e2e-watch", max_iterations=60)
        provider.policy = ticking(host, 20, writes(host, 33, "p") + [{"content": "Eleven hours of edits."}])
        history = agent.run_conversation("Port the parser, file by file.", conversation_history=[])["messages"]

        assert host.handoffs.read_text().split() == ["e2e-watch", "--actualize"], "80 % of 12 h wrote one handoff"
        continuation = host.repl._pending_input.get_nowait()
        assert continuation.startswith("[keep-going]") and host.repl._pending_input.empty(), "a new run follows"

        provider.policy = ticking(host, 2, until_stopped({"tool": "terminal", "args": {"command": FAILING}}))
        history = agent.run_conversation(continuation, conversation_history=history)["messages"]

    stops = [t for t in tool_texts(history) if "watchdog: Stopped as stuck" in t]
    assert stops and "FAIL: test_parse_nested" in stops[0], "the stuck report names the repeated failure"
    assert [(tool, args["kind"]) for tool, args in host.kanban] == [("kanban_block", "needs_input")]
    assert "FAIL: test_parse_nested" in host.kanban[0][1]["reason"]
    assert host.repl._pending_input.empty(), "a stopped run is not continued"


def test_REQ_019__watchdog_and_checkpoints_24_hours_in_total_stop_with_state(host):
    runs, message, history = 0, "Migrate the database, file by file.", []
    with FakeProvider(scripted([])) as provider:
        agent = new_agent(provider, "e2e-day", max_iterations=60)
        while message is not None and runs < 5:
            runs += 1
            provider.policy = ticking(host, 20, until_stopped(writes(host, 1, "m%d_" % runs)[0], limit=33)
                                      + [{"content": "Run %d ends here." % runs}])  # 11 hours per run
            history = agent.run_conversation(message, conversation_history=history)["messages"]
            message = None if host.repl._pending_input.empty() else host.repl._pending_input.get_nowait()

    stops = [t for t in tool_texts(history) if "watchdog: Stopped: the task has run" in t]
    assert runs == 3 and stops, "each checkpoint continued the task in a new run until 24 hours in total"
    assert "24.0 h in total" in stops[0] and "Last progress at turn" in stops[0], "the stop reports the task state"
    assert len(host.handoffs.read_text().splitlines()) == 2
