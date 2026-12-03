"""The watchdog keeps a digest and a bounded, redacted excerpt of tool results, never the results
themselves (Astra review round 1, watchdog major).

``Watchdog`` runs on an injected clock with recording effects; the plugin runs against a host shaped
like Hermes's PluginContext on a private in-process ``HERMES_HOME``. Hermes's redactor is real.
"""
import importlib.util
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "keep-going"
KEY = "sk-proj-" + "Ab3dEf6hIj9lMn2pQr5tUv8xYz1bCd4fGh7jKl0n"
MIDDLE = KEY[6:-4]


def load(name, module_name):
    spec = importlib.util.spec_from_file_location(module_name, PLUGIN_DIR / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Host:
    def __init__(self, settings):
        self.hooks, self.settings = {}, settings

    def register_hook(self, name, callback, **kwargs):
        self.hooks.setdefault(name, []).append(callback)

    def inject_message(self, content, role="user", **kwargs):
        return True

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def session_cwd(self):
        return None

    def fire(self, name, **kwargs):
        return [r for r in (cb(**kwargs) for cb in self.hooks.get(name, [])) if r is not None]


def test_the_watchdog_retains_no_tool_result_beyond_a_bounded_excerpt():
    stops = []
    effects = type("E", (), {"stop": lambda self, r: stops.append(r), "block_task": lambda *a: None,
                             "write_handoff": lambda self: None, "continue_in_new_run": lambda self: None})()
    dog = load("watchdog.py", "kg_reports_watchdog").Watchdog(clock=lambda: 0.0, effects=effects,
                                                               run_budget_seconds=None)
    huge = "FAIL " + "z" * 5_000_000

    for _ in range(9):
        dog.on_turn(tool_results=(huge,))

    assert stops, "the repeated result stops the run"
    retained = [v for v in vars(dog).values() if isinstance(v, str) and len(v) > 1_000]
    assert retained == [], "only a digest and a bounded excerpt are kept"


@pytest.fixture
def plugin(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    module = load("__init__.py", "kg_reports_plugin")
    monkeypatch.setattr(module, "_run_budget_seconds", lambda: None)
    host = Host({"watchdog": {"enabled": True}})
    module.register(host)
    return host


def test_a_stuck_report_quotes_only_redacted_text(plugin):
    plugin.fire("pre_llm_call", session_id="s1", user_message="deploy it")
    plugin.fire("pre_api_request", session_id="s1", api_call_count=1)
    for _ in range(9):
        plugin.fire("post_tool_call", tool_name="terminal", args={}, session_id="s1",
                    result='{"output": "auth failed for ' + KEY + '", "exit_code": 1}')
        plugin.fire("pre_api_request", session_id="s1", api_call_count=2)

    (blocked,) = plugin.fire("pre_tool_call", tool_name="terminal", args={}, session_id="s1")
    report = blocked["message"]
    assert "auth failed for" in report
    assert [MIDDLE[i:i + 4] for i in range(len(MIDDLE) - 3) if MIDDLE[i:i + 4] in report] == []
