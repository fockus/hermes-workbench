"""keep-going progress watchdog (compaction-quality Task 6: REQ-019, REQ-020, REQ-021, scenario 6).

``Watchdog`` runs on an injected clock with recording effects. The plugin wiring runs the real
``keep-going`` package against a host shaped like Hermes's PluginContext; the external boundaries
faked are the Hermes config read, the kanban tool dispatch and the handoff script (a real script
written to a temp dir).
"""
import importlib.util
import json
import logging
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "keep-going"
HOUR = 3600.0


def load(name):
    spec = importlib.util.spec_from_file_location("kg_test_" + name, PLUGIN_DIR / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class Effects:
    """Records each call of the watchdog's Effects protocol as ``(method, *args)``."""

    def __init__(self):
        self.log = []
        for name in ("stop", "block_task", "write_handoff", "continue_in_new_run"):
            setattr(self, name, lambda *args, name=name: self.log.append((name, *args)))

    def names(self):
        return [entry[0] for entry in self.log]


def dog(budget=None, kanban=None, started=None):
    clock, effects = Clock(), Effects()
    watchdog = load("watchdog.py").Watchdog(clock=clock, effects=effects, run_budget_seconds=budget,
                                            kanban_task_id=kanban, task_started_at=started)
    return watchdog, clock, effects


def stuck_run(kanban=None):
    """Three turns with new results, then the same failing result every 10 s; returns effects and the idle turn of the stop."""
    watchdog, clock, effects = dog(kanban=kanban)
    for i in range(3):
        clock.now += 10
        watchdog.on_turn(tool_results=("built step %d" % i, "FAIL: test_parse"), todo_revision=1)
    for turn in range(1, 16):
        clock.now += 10
        watchdog.on_turn(tool_results=("FAIL: test_parse",), todo_revision=1)
        if "stop" in effects.names():
            return effects, turn
    return effects, None


# --- Watchdog (REQ-019, REQ-020, REQ-021) -----------------------------------------------------------

def test_steady_file_edits_for_11_hours_never_stop():
    watchdog, clock, effects = dog()
    for _ in range(100):
        clock.now += 400
        watchdog.on_turn(file_mutated=True, tool_results=("same output",))

    assert effects.log == []


def test_repeated_identical_result_stops_after_8_turns_with_a_report():
    effects, turn = stuck_run()

    assert turn == 8
    (report,) = [entry[1] for entry in effects.log if entry[0] == "stop"]
    assert "built step 2" in report and "FAIL: test_parse" in report
    assert "block_task" not in effects.names()


def test_stuck_kanban_run_blocks_its_task_with_the_report():
    effects, _ = stuck_run(kanban="t-42")

    blocks = [entry for entry in effects.log if entry[0] == "block_task"]
    stops = [entry[1] for entry in effects.log if entry[0] == "stop"]
    assert blocks == [("block_task", "t-42", stops[0])]


def test_30_minutes_without_progress_stops_even_before_8_turns():
    watchdog, clock, effects = dog()
    watchdog.on_turn(file_mutated=True, tool_results=("FAIL: same",))
    for _ in range(2):
        clock.now += 11 * 60
        watchdog.on_turn(tool_results=("FAIL: same",))
    assert "stop" not in effects.names()

    clock.now += 11 * 60
    watchdog.on_turn(tool_results=("FAIL: same",))

    assert "stop" in effects.names()


def test_todo_revision_change_counts_as_progress():
    watchdog, clock, effects = dog()
    for revision in range(20):
        clock.now += 10
        watchdog.on_turn(tool_results=("FAIL: same",), todo_revision=revision)

    assert effects.log == []


def test_a_stopped_watchdog_reports_once():
    effects, _ = stuck_run()

    assert effects.names().count("stop") == 1


def test_80_percent_of_the_run_budget_writes_a_handoff_then_continues_once():
    budget = 12 * HOUR
    watchdog, clock, effects = dog(budget=budget)
    seen_at = None
    for i in range(80):
        clock.now += 600
        watchdog.on_turn(file_mutated=True, tool_results=("edit %d" % i,))
        if seen_at is None and effects.log:
            seen_at = clock.now

    assert 0.8 * budget <= seen_at < 0.8 * budget + 600
    assert effects.names() == ["write_handoff", "continue_in_new_run"]


def test_no_run_budget_means_no_checkpoint():
    watchdog, clock, effects = dog(budget=None)
    for i in range(50):
        clock.now += 3600
        watchdog.on_turn(file_mutated=True, tool_results=("edit %d" % i,))
        if clock.now >= 23 * HOUR:
            break

    assert effects.log == []


def test_task_running_24_hours_in_total_stops_with_its_state():
    watchdog, clock, effects = dog(budget=1e9, started=-23 * HOUR)
    for i in range(5):
        clock.now += 600
        watchdog.on_turn(file_mutated=True, tool_results=("edit %d" % i,))
    assert effects.log == []

    clock.now += 900
    watchdog.on_turn(file_mutated=True, tool_results=("edit late",))

    (report,) = [entry[1] for entry in effects.log if entry[0] == "stop"]
    assert "24" in report and "edit late" in report
    assert "continue_in_new_run" not in effects.names()


# --- Plugin wiring ------------------------------------------------------------------------------------

class Host:
    """The slice of Hermes's PluginContext keep-going uses; several callbacks per hook, like Hermes."""

    def __init__(self, settings=None):
        self.hooks, self.injected, self.settings = {}, [], settings or {}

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
def plugin(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes")), monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    module = load("__init__.py")
    monkeypatch.setattr(module, "_run_budget_seconds", lambda: None)
    return module


def wired(module, **watchdog):
    host = Host({"watchdog": {"enabled": True, **watchdog}})
    module.register(host)
    return host


def todo(host, revision, session="s1"):
    host.fire("post_tool_call", tool_name="todo_list", args={}, session_id=session, result=json.dumps(
        {"todos": [{"id": "1", "content": "fix the parser", "status": "in_progress"}], "revision": revision}))


def failing_iterations(host, n, session="s1"):
    for _ in range(n):
        host.fire("post_tool_call", tool_name="terminal", args={}, session_id=session,
                  result='{"output": "FAIL: test_parse", "exit_code": 1}')
        host.fire("pre_api_request", session_id=session, api_call_count=2)


def test_without_watchdog_settings_the_plugin_registers_only_its_existing_hooks(plugin):
    host = Host()
    plugin.register(host)

    assert sorted(host.hooks) == ["post_llm_call", "post_tool_call", "pre_llm_call", "pre_verify"]
    assert all(len(callbacks) == 1 for callbacks in host.hooks.values())


def test_stuck_run_blocks_tools_with_the_report_and_ends_continuations(plugin):
    host = wired(plugin)
    host.fire("pre_llm_call", session_id="s1", user_message="fix the parser")
    todo(host, 1)
    host.fire("pre_api_request", session_id="s1", api_call_count=1)

    failing_iterations(host, 9)  # the first failing result is new, then 8 turns without progress

    (block,) = host.fire("pre_tool_call", tool_name="terminal", args={}, session_id="s1")
    assert block["action"] == "block" and "FAIL: test_parse" in block["message"]
    assert host.fire("pre_verify", session_id="s1", final_response="Working.", changed_paths=[]) == []
    host.fire("post_llm_call", session_id="s1", assistant_response="Working.")
    assert host.injected == []

    host.fire("pre_llm_call", session_id="s1", user_message="try the other approach")
    assert host.fire("pre_tool_call", tool_name="terminal", args={}, session_id="s1") == []


def test_stuck_kanban_worker_blocks_its_task_as_needs_input(plugin, monkeypatch):
    calls = []
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t-42")
    monkeypatch.setattr(plugin, "_dispatch_tool", lambda name, args: calls.append((name, args)) or "{}")
    host = wired(plugin, stuck_turns=3)
    host.fire("pre_llm_call", session_id="s1", user_message="work the card")
    host.fire("pre_api_request", session_id="s1", api_call_count=1)

    failing_iterations(host, 4)

    assert len(calls) == 1 and calls[0][0] == "kanban_block"
    assert calls[0][1]["kind"] == "needs_input" and "FAIL: test_parse" in calls[0][1]["reason"]


def checkpoint_run(plugin, monkeypatch, tmp_path, **settings):
    """One session run to 85 % of a 100-second budget, its turn ended; HOME is private. Returns the host."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    now = [1000.0]
    monkeypatch.setattr(plugin, "_now", lambda: now[0])
    monkeypatch.setattr(plugin, "_run_budget_seconds", lambda: 100.0)
    host = wired(plugin, **settings)
    host.cwd = str(tmp_path)
    host.fire("pre_llm_call", session_id="s1", user_message="long task")
    host.fire("pre_api_request", session_id="s1", api_call_count=1)
    now[0] += 85
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1", result='{"success": true}')
    host.fire("pre_api_request", session_id="s1", api_call_count=2)
    assert host.fire("pre_verify", session_id="s1", final_response="Wrapping up.", changed_paths=["a.py"]) == []
    host.fire("post_llm_call", session_id="s1", assistant_response="Wrapping up this run.")
    return host


SCRIPTS = {"configured": ("configured.sh",), "skills": ("skills", "scripts", "mb-handoff.sh"),
           "home": ("home", ".claude", "skills", "memory-bank", "scripts", "mb-handoff.sh")}


@pytest.mark.parametrize("configured, skills_root, ran", [
    (True, "skills", "configured"), (False, "skills", "skills"), (False, None, "home"), (False, "no-skills", None),
], ids=["configured-script", "under-mb-skills-root", "unset-falls-back-to-claude-skills", "missing-warns"])
def test_run_budget_checkpoint_runs_the_handoff_script_and_queues_a_new_run(
        plugin, monkeypatch, tmp_path, caplog, configured, skills_root, ran):
    for where, parts in SCRIPTS.items():
        script = tmp_path.joinpath(*parts)
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text('#!/usr/bin/env bash\necho "$PWD $*" > "%s"\n' % (tmp_path / ("ran-" + where)))
    monkeypatch.delenv("MB_SKILLS_ROOT", raising=False)
    if skills_root:
        monkeypatch.setenv("MB_SKILLS_ROOT", str(tmp_path / skills_root))

    with caplog.at_level(logging.WARNING):
        host = checkpoint_run(plugin, monkeypatch, tmp_path,
                              **({"handoff_script": str(tmp_path / "configured.sh")} if configured else {}))

    assert [w for w in SCRIPTS if (tmp_path / ("ran-" + w)).exists()] == ([ran] if ran else [])
    if ran:
        cwd, flag = (tmp_path / ("ran-" + ran)).read_text().split()
        assert Path(cwd).resolve() == tmp_path.resolve() and flag == "--actualize"
    else:
        assert str(tmp_path.joinpath("no-skills", "scripts", "mb-handoff.sh")) in caplog.text
    assert len(host.injected) == 1 and host.injected[0].startswith("[keep-going]") and "handoff" in host.injected[0]
