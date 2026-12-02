"""Stock Hermes for the code-mode wiring and integration tests (spec Task 15).

The plugins load through a fresh stock ``PluginManager`` exactly as a discovery sweep loads them:
the sweep's discovered flag is set first, then ``_load_plugin`` imports each directory plugin as
``hermes_plugins.<slug>`` with only its own folder searchable and runs ``register(ctx)`` on the
stock deadline worker with a real ``PluginContext``. The repo root is taken off ``sys.path`` and
the repo's own ``codemode``/``compaction`` modules out of ``sys.modules`` while the harness lives,
so an absolute import between plugin modules fails here as it would in a live Hermes.

Tool calls go through ``model_tools.handle_function_call``, hooks through the stock dispatch of
this manager, the CLI through Hermes' own ``_attach_plugin_cli_command``. HOME and HERMES_HOME
are the per-test ones of tests/codemode/conftest.py (in-process only).
"""

from __future__ import annotations

import argparse
import contextlib
import io
import itertools
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
PLUGIN_DIRS = {"codemode": REPO / "codemode", "compaction": REPO / "compaction" / "plugin"}
_CALLS = itertools.count(1)


class StockHermes:
    def __init__(self, monkeypatch, *plugins: str, dirs: dict[str, Path] | None = None):
        import model_tools  # noqa: F401  (the built-in tools, registered before any plugin as in a session)
        import toolsets
        from hermes_cli import plugins as hermes_plugins
        from hermes_cli.plugins_manifest import PluginManifest

        monkeypatch.setattr(sys, "path", [p for p in sys.path if p and Path(p).resolve() != REPO])
        for name in [m for m in sys.modules if m.split(".")[0] in ("codemode", "compaction")]:
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.setattr(toolsets, "_HERMES_CORE_TOOLS", list(toolsets._HERMES_CORE_TOOLS))
        self.manager = hermes_plugins.PluginManager()
        self.manager._discovered = True  # a sweep sets the flag before it loads the first plugin
        monkeypatch.setattr(hermes_plugins, "get_plugin_manager", lambda: self.manager)
        self._before = {m for m in sys.modules if m.startswith("hermes_plugins.")}
        folders = {**PLUGIN_DIRS, **(dirs or {})}
        for name in plugins:
            self.manager._load_plugin(PluginManifest(name=name, key=name, source="user", path=str(folders[name])))
        self.loaded = {name: self.manager._plugins[name] for name in plugins}

    def module(self, name: str = "codemode") -> Any:
        return self.loaded[name].module

    def tool_entry(self, name: str = "codemode") -> Any:
        from tools.registry import registry

        return registry.get_entry(name)

    def call(self, code: str, session: str, task: str | None = None) -> dict:
        """One codemode call as the agent loop makes it."""
        import model_tools

        raw = model_tools.handle_function_call("codemode", {"code": code}, task_id=task or session,
                                               tool_call_id="cm-stock-%d" % next(_CALLS), session_id=session)
        return json.loads(raw)

    def fire(self, hook: str, **payload: Any) -> list:
        from hermes_cli.lifecycle import invoke_hook

        return invoke_hook(hook, **payload)

    def add_hook(self, hook: str, callback: Any) -> None:
        self.manager._hooks.setdefault(hook, []).append(callback)

    def sections(self, session: str) -> list[str]:
        info = {"session_id": session, "model": "m", "provider": "p", "platform": "cli"}
        return [s.content for s in self.manager.render_system_prompt_sections(info)]

    def cli(self, *argv: str) -> tuple[int | None, str]:
        return run_cli(self.manager._cli_commands, *argv)

    def close(self) -> None:
        """Unload, and drop the plugin modules this load imported: a later test must not find a stale
        ``hermes_plugins.compaction.spill`` (code-mode looks the live one up in sys.modules)."""
        self.manager.unload()
        for name in [m for m in sys.modules if m.startswith("hermes_plugins.") and m not in self._before]:
            del sys.modules[name]


def run_cli(commands: dict[str, dict], *argv: str) -> tuple[int | None, str]:
    """``hermes <argv>`` over registered plugin CLI commands, attached by Hermes' own
    ``_attach_plugin_cli_command``; returns (exit code, output)."""
    from hermes_cli.main import _attach_plugin_cli_command

    root = argparse.ArgumentParser(prog="hermes")
    sub = root.add_subparsers(dest="command")
    for name, info in commands.items():
        _attach_plugin_cli_command(sub, {"name": name, **info})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            args = root.parse_args(list(argv))
            rc = args.func(args)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, buf.getvalue()


def model_call(call_id: str, name: str, args: dict) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def agent_turn(home: Path, toolsets: list[str], steps: list[list], prepare: Any = None) -> tuple[Any, dict]:
    """One real ``AIAgent.run_conversation`` turn with a mocked model client: each step is the tool
    calls of one model response (``model_call``), then the model answers "done". ``prepare(agent)``
    runs before the turn. Returns the agent and the turn result."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from run_agent import AIAgent

    def response(tool_calls=None, content=""):
        message = SimpleNamespace(content=content, tool_calls=tool_calls)
        finish = "tool_calls" if tool_calls else "stop"
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)], model="m", usage=None)

    (home / "logs").mkdir(parents=True, exist_ok=True)
    with patch("agent.process_bootstrap.OpenAI"), patch("run_agent._hermes_home", home), \
            patch("agent.model_metadata.fetch_model_metadata", return_value={}):
        agent = AIAgent(api_key="k", base_url="https://openrouter.ai/api/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, enabled_toolsets=toolsets)
    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = [response(step) for step in steps] + [response(content="done")]
    agent._cached_system_prompt, agent._use_prompt_caching = "You are helpful.", False
    agent.compression_enabled = agent.save_trajectories = False
    if prepare is not None:
        prepare(agent)
    with patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"), \
            patch.object(agent, "_cleanup_task_resources"):
        return agent, agent.run_conversation("go")


def tool_results(turn: dict) -> list[str]:
    return [m["content"] for m in turn["messages"] if m.get("role") == "tool"]
