"""Test doubles for hermes-subagents: a recording PluginContext, a stand-in for stock delegate_task
(the external boundary deliveries go through), a minimal DelegationProvider and a temporary
kanban.db opened through the stock kanban API."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping


class FakeContext:
    """The PluginContext subset the plugin registers through, recorded instead of installed."""

    def __init__(self, settings: Mapping[str, Any] | None = None):
        self.plugin_id = "subagents"
        self.settings = dict(settings or {})
        self.hooks: dict[str, list[Callable]] = {}
        self.tools: dict[str, SimpleNamespace] = {}
        self.commands: dict[str, Callable] = {}
        self.cli: dict[str, SimpleNamespace] = {}
        self.providers: list = []
        self.injected: list[tuple[str, str]] = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def register_hook(self, hook_name: str, callback: Callable, **_: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Callable, **kw: Any) -> None:
        self.tools[name] = SimpleNamespace(name=name, toolset=toolset, schema=schema, handler=handler, **kw)

    def register_command(self, name: str, handler: Callable, description: str = "", **_: Any) -> None:
        self.commands[name.lstrip("/")] = handler

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn=None, **_: Any) -> None:
        self.cli[name] = SimpleNamespace(setup_fn=setup_fn, handler_fn=handler_fn)

    def register_delegation_provider(self, provider: Any) -> None:
        self.providers.append(provider)

    def inject_message(self, content: str, role: str = "user", **_: Any) -> bool:
        self.injected.append((content, role))
        return True

    @property
    def registrations(self) -> int:
        return sum(map(len, (self.hooks, self.tools, self.commands, self.cli, self.providers)))


class FakeDelegateRunner:
    """Replaces ``tools.delegate_tool.delegate_task``; records each call's keyword arguments."""

    def __init__(self, monkeypatch, reply: Mapping[str, Any] | None = None):
        import tools.delegate_tool as delegate_tool

        self.calls: list[dict[str, Any]] = []
        self.reply = json.dumps(dict(reply or {"status": "ok"}))
        monkeypatch.setattr(delegate_tool, "delegate_task", self)

    def __call__(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return self.reply

    def to(self, subagent_id: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c.get("subagent_id") == subagent_id]


def fake_provider(route: Mapping[str, Any] | None = None, parameters: Mapping[str, Any] | None = None):
    """A conforming DelegationProvider named ``fake`` that answers every task with ``route``."""
    from agent.delegation_provider import DelegationProvider

    class FakeProvider(DelegationProvider):
        name = "fake"

        def task_parameters(self, config):
            return dict(parameters or {})

        def route_task(self, task, config):
            self.seen = dict(task)
            return dict(route or {})

    return FakeProvider()


class StockHooks:
    """Hermes' own hook dispatch (a fresh ``PluginManager``) carrying only the callbacks under test:
    payload narrowing, pre_tool_call merging (modify accumulates, block wins) and timeouts are stock."""

    def __init__(self, monkeypatch):
        from hermes_cli import plugins

        self.manager = plugins.PluginManager()
        monkeypatch.setattr(plugins, "_delivery_manager", lambda: self.manager)

    def add(self, hook: str, callback: Callable) -> None:
        self.manager._hooks.setdefault(hook, []).append(callback)

    def tool(self, tool_name: str, args: Mapping[str, Any], session: str, turn: str = "t1", call_id: str = ""):
        """The stock directive for one tool call: ``.action``, ``.message``, ``.modified_args``."""
        from hermes_cli.plugins import _get_pre_tool_call_directive_details

        return _get_pre_tool_call_directive_details(tool_name, dict(args), session_id=session, turn_id=turn,
                                                    tool_call_id=call_id)

    def fire(self, hook: str, **payload: Any) -> list:
        from hermes_cli.lifecycle import invoke_hook

        return invoke_hook(hook, **payload)

    def user_turn(self, session: str, text: str, turn: str = "t1", first: bool = False, **row: Any) -> list:
        """A main-agent turn; like stock, ``conversation_history`` ends with this turn's user row
        (agent/turn_context.py:1293,1348), and ``row`` adds what stock stamps on a synthesized turn
        (``display_kind``, ``display_metadata``: _stage_turn_user_message)."""
        history = [{"role": "user", "content": text, **row}]
        return self.fire("pre_llm_call", session_id=session, user_message=text, turn_id=turn,
                         conversation_history=history, is_first_turn=first, model="m", platform="cli")


@contextmanager
def parent_turn(session: str, turn: str = "t1", provider: str = "anthropic"):
    """Inside the parent's turn, as stock routes a call's tasks (agent/turn_facade.py binds the active subagent
    parent); ``route_task`` of this plugin's provider finds the staged slot through it."""
    from agent.subagent_lifecycle import bind_subagent_parent

    with bind_subagent_parent(SimpleNamespace(session_id=session, _current_turn_id=turn, provider=provider)):
        yield


def route_staged(calls: Any, session: str, turn: str, tasks: list) -> None:
    """Stock routes each task of a call it executes, by its index (tools/delegate_tool_routes.py ``_route_one``);
    through this plugin's provider that marks the staged slot routed (``Launcher.admit`` -> ``Calls.route``). Tests
    of the enforcer alone, with no provider, take that step directly."""
    for index, task in enumerate(tasks):
        calls.route(session, turn, index, task)


def temp_kanban() -> tuple[sqlite3.Connection, Path]:
    """A fresh kanban.db under the test's HERMES_HOME, opened by the stock ``kanban_db_connect.connect``."""
    from hermes_cli import kanban_db, kanban_db_connect

    path = kanban_db.kanban_db_path()
    return kanban_db_connect.connect(path), path
