"""In-process Hermes for the phase 1 integration tests: the real plugin registered through a real
``PluginContext`` into a fresh ``PluginManager``; tool-call directives, lifecycle hooks, routing and
message injection all run through stock Hermes code. HOME/HERMES_HOME are the per-test ones of
tests/subagents/conftest.py (set in-process only); the live ~/.hermes is never read or written."""

from __future__ import annotations

import json
import os
import queue
import time
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
from sa_fakes import StockHooks

CFG = {"backend": "subagents", "max_spawn_depth": 5}


def write_agent(folder: Path, name: str, body: str, **front: Any) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", "name: %s" % name, "description: %s agent" % name]
    lines += ["%s: %s" % (k, ", ".join(v) if isinstance(v, list) else v) for k, v in front.items()]
    path = folder / ("%s.md" % name)
    path.write_text("\n".join([*lines, "---", body, ""]), encoding="utf-8")
    return path


def write_config(hermes_home: Path, settings: dict | None = None, delegation: dict | None = None) -> Path:
    data: dict[str, Any] = {"model": {"default": "some-model"}}
    if settings:
        data["plugins"] = {"entries": {"subagents": {"settings": dict(settings)}}}
    if delegation:
        data["delegation"] = dict(delegation)
    path = hermes_home / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def write_console(project: Path, text: str) -> Path:
    """The bot's orchestrator-console.md, last changed two minutes ago."""
    bank = project / ".memory-bank"
    bank.mkdir(exist_ok=True)
    path = bank / "orchestrator-console.md"
    path.write_text(text, encoding="utf-8")
    past = time.time() - 120
    os.utime(path, (past, past))
    return path


def credentials(route, parent_agent):
    """The credential store's answer for a route (an external boundary): the routed provider, else the parent's."""
    provider = route.get("provider") or parent_agent.provider
    return {"provider": provider, "model": route.get("model") or getattr(parent_agent, "model", "some-model"),
            "base_url": "https://%s.invalid" % provider, "api_key": "test-key", "api_mode": None,
            "request_overrides": route.get("request_overrides")}


class Parent:
    """The parent agent of a spawning turn (what stock binds as the turn's active subagent parent)."""

    def __init__(self, session_id: str, provider: str = "anthropic"):
        self.session_id, self._current_turn_id, self.provider = session_id, "t1", provider


def drop_plugin_modules() -> None:
    """A Hermes restart: the next import builds every process singleton (limiter, store) anew."""
    for name in [m for m in sys.modules if m == "subagents" or m.startswith("subagents.")]:
        del sys.modules[name]


class FakeCli:
    """The classic CLI host `inject_message` queues into (stock `plugins_injection`)."""

    def __init__(self) -> None:
        self._pending_input: queue.Queue = queue.Queue()
        self._interrupt_queue: queue.Queue = queue.Queue()
        self._agent_running = False

    def injected(self) -> list[str]:
        return list(self._pending_input.queue)


class Hermes:
    """One Hermes process with the plugin loaded; ``tool``/``turn``/``fire`` dispatch through stock code."""

    def __init__(self, monkeypatch, project: Path):
        from hermes_cli.plugins_context import PluginContext
        from hermes_cli.plugins_manifest import PluginManifest

        monkeypatch.chdir(project)
        self.monkeypatch = monkeypatch
        self.stock = StockHooks(monkeypatch)
        self.manager = self.stock.manager
        self.cli = FakeCli()
        self.manager._cli_ref = self.cli
        self.ctx = PluginContext(PluginManifest(name="subagents", key="subagents"), self.manager)
        import subagents

        subagents.register(self.ctx)

    @property
    def scope(self) -> str:
        return self.manager.scope_key

    def hooks(self) -> dict[str, list]:
        return {k: v for k, v in self.manager._hooks.items() if v}

    def plugin_tools(self) -> dict[str, Any]:
        from tools.registry import registry

        return {n: e for n, e in registry._merged_tools(self.scope).items() if e.toolset == "subagents"}

    def tool(self, tool: str, args: dict, session: str, turn: str = "t1", call_id: str = ""):
        return self.stock.tool(tool, args, session, turn, call_id)

    def turn(self, session: str, text: str, turn: str = "t1", first: bool = False, **row: Any) -> str:
        results = self.stock.user_turn(session, text, turn, first, **row)
        return "\n".join(r.get("context", "") for r in results if isinstance(r, dict) and r.get("context"))

    def fire(self, hook: str, **payload: Any) -> list:
        return self.stock.fire(hook, **payload)

    def route(self, task: dict, session: str = "main", turn: str = "t1") -> dict:
        """The task's route as stock resolves it (tools/delegate_tool_routes.py ``resolve_task_routes``: the active
        provider, stock's task index, the parent bound for its turn); a refused route raises its error."""
        import tools.delegate_tool_routes as routes
        from agent.delegation_provider import DelegationRouteError
        from agent.subagent_lifecycle import bind_subagent_parent

        self.monkeypatch.setattr(routes, "_resolve_delegation_credentials", credentials)
        parent = Parent(session)
        parent._current_turn_id = turn
        with bind_subagent_parent(parent):
            found, error = routes.resolve_task_routes([task], CFG, parent)
        if error or found[0].error:
            raise DelegationRouteError(error or found[0].error)
        return found[0].routing_cfg

    def spawn(self, parent: str, goal: str, sid: str | None, turn: str = "t1", **task: Any) -> SimpleNamespace:
        """delegate_task as stock runs it: directive, route, then subagent_start unless ``sid`` is None; each start
        consumes the lease its own route took."""
        from subagents.launch import LEDGER

        directive = self.tool("delegate_task", {"tasks": [{"goal": goal, **task}]}, parent, turn, "call-%s" % goal)
        if directive.action == "block":
            return SimpleNamespace(blocked=directive.message, task=None, route=None, session=None)
        final = dict(((directive.modified_args or {}).get("tasks") or [{"goal": goal, **task}])[0])
        route = self.route(final, parent, turn)
        if sid is not None:
            self.start(parent, sid, goal, turn)
            assert str(LEDGER.held.get("child-%s" % sid, "")).startswith("launch-"), "the start took no routed lease"
        self.fire("transform_tool_result", tool_name="delegate_task", args={"tasks": [final]}, session_id=parent,
                  task_id=parent, turn_id=turn, tool_call_id="call-%s" % goal, result=json.dumps({"results": []}))
        return SimpleNamespace(blocked=None, task=final, route=route, session="child-%s" % sid, sid=sid)

    def start(self, parent: str, sid: str, goal: str, turn: str = "t1") -> None:
        self.fire("subagent_start", parent_session_id=parent, parent_turn_id=turn, parent_subagent_id=None,
                  child_session_id="child-%s" % sid, child_subagent_id=sid, child_role="leaf", child_goal=goal)

    def stop(self, parent: str, sid: str, summary: str = "done") -> None:
        self.fire("subagent_stop", parent_session_id=parent, parent_turn_id="t1", child_session_id="child-%s" % sid,
                  child_role="leaf", child_summary=summary, child_status="completed", tool_call_history=[],
                  duration_ms=5)

    def cli_command(self, argv: list[str], answer: str = "") -> str:
        import argparse
        import contextlib
        import io

        entry = self.manager._cli_commands["subagents"]
        parser = argparse.ArgumentParser(prog="hermes")
        node = parser.add_subparsers(dest="command").add_parser("subagents")
        entry["setup_fn"](node)
        args = parser.parse_args(["subagents", *argv])
        out, old = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(answer)
        try:
            with contextlib.redirect_stdout(out):
                entry["handler_fn"](args)
        finally:
            sys.stdin = old
        return out.getvalue()


ROWS = {"queue": "SELECT agent_id, provider, root_task FROM subagents_queue",
        "names": "SELECT name, subagent_id, state FROM subagents_names",
        "messages": "SELECT sender, recipient, subagent_id, delivery, text FROM subagents_messages"}


def kanban_rows(table: str) -> list[tuple]:
    """The plugin's rows in the stock kanban.db: ``queue``, ``names`` or ``messages``."""
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing() as conn:
        return [tuple(r) for r in conn.execute(ROWS[table])]
