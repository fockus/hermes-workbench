"""The PluginContext the code-mode contract checkers register the plugin into (see cm_contract_bench)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from cm_contract_support import parse_output


class Ctx:
    """The PluginContext subset a plugin registers through, recorded; ``install`` also fills the registry."""

    def __init__(self, settings: dict | None = None, install: bool = False):
        self.plugin_id, self.profile_name = "codemode", "default"
        self.settings, self.install = dict(settings or {}), install
        self.tools: dict[str, SimpleNamespace] = {}
        self.hooks: dict[str, list] = {}
        self.cli: dict[str, SimpleNamespace] = {}
        self.commands: dict[str, Callable] = {}
        self.sections: list[SimpleNamespace] = []
        self.injected: list[str] = []
        self.overrides: list[str] = []
        self.installed: list[str] = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def has_plugin(self, plugin_id: str) -> bool:
        return False

    def on_unload(self, callback: Callable) -> None:
        return None

    def session_cwd(self) -> str:
        return str(Path.cwd())

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Callable, check_fn=None,
                      requires_env=None, is_async: bool = False, description: str = "", emoji: str = "",
                      override: bool = False) -> Any:
        self.tools[name] = SimpleNamespace(name=name, toolset=toolset, schema=schema, handler=handler,
                                           is_async=is_async, check_fn=check_fn)
        if override:
            self.overrides.append(name)
        if self.install:
            from tools.registry import registry

            registry.register(name=name, toolset=toolset, schema=schema, handler=handler, check_fn=check_fn,
                              is_async=is_async, description=description)
            self.installed.append(name)
        return self.tools[name]  # stock returns a registration handle; None means refused

    def register_hook(self, hook_name: str, callback: Callable, **_: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn=None, description: str = ""):
        self.cli[name] = SimpleNamespace(setup_fn=setup_fn, handler_fn=handler_fn)

    def register_command(self, name: str, handler: Callable, description: str = "", **_: Any) -> None:
        self.commands[name.lstrip("/")] = handler

    def register_system_prompt_section(self, id: str, content, *, position: str = "after_memory",
                                       max_chars: int = 8000) -> None:
        self.sections.append(SimpleNamespace(id=id, content=content, position=position, max_chars=max_chars))

    def inject_message(self, content: str, role: str = "user", **_: Any) -> bool:
        self.injected.append(content)
        return True

    def post_message(self, text: str) -> None:
        self.injected.append(text)

    def close(self) -> None:
        if self.installed:
            from tools.registry import registry

            for name in self.installed:
                registry.deregister(name)
            self.installed.clear()

    # ── what the checkers read ──────────────────────────────────────────────

    def rendered_sections(self, session: str = "cm-prompt") -> list[str]:
        info = {"session_id": session, "platform": "cli", "model": "contract"}
        return [s.content(info) if callable(s.content) else str(s.content) for s in self.sections]

    def description(self) -> str | None:
        tool = self.tools.get("codemode")
        return None if tool is None else json.dumps(tool.schema, sort_keys=True)

    def run(self, code: str, session: str = "cm-s1") -> dict:
        tool = self.tools.get("codemode")
        if tool is None:
            return parse_output({"error": "codemode is not registered"})
        try:
            raw = call_handler(tool.handler, {"code": code}, session_id=session, task_id=session)
        except Exception as exc:  # Hermes' registry turns a raising handler into a tool error the same way
            raw = json.dumps({"error": "Error executing codemode: %s: %s" % (type(exc).__name__, exc)})
        return parse_output(raw)

    def _parser(self) -> argparse.ArgumentParser | None:
        entry = self.cli.get("codemode")
        if entry is None:
            return None
        root = argparse.ArgumentParser(prog="hermes")
        sub = root.add_subparsers(dest="command").add_parser("codemode")
        entry.setup_fn(sub)
        if entry.handler_fn is not None:
            sub.set_defaults(func=entry.handler_fn)
        return root

    def cli_parses(self, *argv: str) -> bool:
        """Does ``hermes codemode <argv>`` parse (without running it)?"""
        root = self._parser()
        if root is None:
            return False
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                root.parse_args(["codemode", *argv])
            except SystemExit:
                return False
        return True

    def cli_run(self, *argv: str) -> str:
        root = self._parser()
        if root is None:
            return ""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                ns = root.parse_args(["codemode", *argv])
                rv = ns.func(ns) if hasattr(ns, "func") else None
            except SystemExit:
                rv = None
        return buf.getvalue() + (rv if isinstance(rv, str) else "")


def call_handler(handler: Callable, args: dict, **kw: Any) -> Any:
    params = inspect.signature(handler).parameters
    if not any(p.kind == p.VAR_KEYWORD for p in params.values()):
        kw = {k: v for k, v in kw.items() if k in params}
    result = handler(args, **kw)
    if inspect.isawaitable(result):
        async def wait():
            return await result

        result = asyncio.run(wait())
    return result


def fire(cb: Callable, **payload: Any) -> Any:
    """Call a hook the way Hermes does: **kwargs callbacks get everything, narrow ones what they name."""
    params = inspect.signature(cb).parameters
    if not any(p.kind == p.VAR_KEYWORD for p in params.values()):
        payload = {k: v for k, v in payload.items() if k in params}
    return cb(**payload)
