"""A host shaped like Hermes's PluginContext for the keep-going plugin tests, and the ``env`` fixture.

``env.start(**watchdog_settings)`` loads a fresh plugin on a private in-process ``HERMES_HOME`` with a
settable clock (``env.now[0]``) and run budget, and returns the ``Host`` it registered on. The host
records injected continuations (``injected``) and messages posted to the session (``posted``); ``post_ok``
False makes ``post_message`` fail as it does in the CLI without a gateway. ``turn`` skips the model request
of a vetoed turn, as Hermes does.
"""
import importlib.util
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "keep-going"
HOUR = 3600.0
FAILING = '{"output": "FAIL: test_parse", "exit_code": 1}'


class Posted:
    def __init__(self, ok):
        self.ok, self.error = ok, None if ok else "no_conversation"


class Host:
    def __init__(self, settings, post_ok=True):
        self.hooks, self.injected, self.posted, self.settings, self.cwd = {}, [], [], settings, None
        self.post_ok = post_ok  # False: the CLI without a live gateway (``post_message`` returns ok=False)

    def register_hook(self, name, callback, **kwargs):
        self.hooks.setdefault(name, []).append(callback)

    def inject_message(self, content, role="user", **kwargs):
        self.injected.append(content)
        return True

    def post_message(self, text):
        self.posted.append(text)
        return Posted(self.post_ok)

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def session_cwd(self):
        return self.cwd

    def fire(self, name, **kwargs):
        return [r for r in (cb(**kwargs) for cb in self.hooks.get(name, [])) if r is not None]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    now = [1_000_000.0]

    def start(watchdog=True, budget=None, post_ok=True, **settings):
        spec = importlib.util.spec_from_file_location("kg_host_plugin", PLUGIN_DIR / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "_now", lambda: now[0])
        monkeypatch.setattr(module, "_run_budget_seconds", lambda: budget)
        host = Host({"watchdog": {"enabled": True, **settings}} if watchdog else {}, post_ok)
        host.cwd, host.module = str(tmp_path), module
        module.register(host)
        return host

    return type("Env", (), {"start": staticmethod(start), "now": now, "home": tmp_path / "hermes"})


def vetoed(results):
    return any(isinstance(r, dict) and r.get("action") == "block" for r in results)


def turn(host, message, session="s1", **kwargs):
    """One run's admission (``pre_llm_call``) and, as Hermes does unless a hook vetoed the turn, its first
    model request; the hook results of the admission."""
    admitted = host.fire("pre_llm_call", session_id=session, user_message=message, **kwargs)
    if not vetoed(admitted):
        host.fire("pre_api_request", session_id=session, api_call_count=1)
    return admitted


def fail_repeatedly(host, n, tool="terminal", args=None, session="s1", result=FAILING):
    for _ in range(n):
        host.fire("post_tool_call", tool_name=tool, args=args or {}, session_id=session, result=result)
        host.fire("pre_api_request", session_id=session, api_call_count=2)


def blocked(host, session="s1"):
    return bool(host.fire("pre_tool_call", tool_name="terminal", args={}, session_id=session))


def halted(host, session="s1"):
    """A watchdog stop refuses the tool call (not a run-budget checkpoint winding the run down)."""
    results = host.fire("pre_tool_call", tool_name="terminal", args={}, session_id=session)
    return any(str(r.get("message")).startswith("[keep-going] watchdog: ") for r in results)  # not WIND_DOWN
