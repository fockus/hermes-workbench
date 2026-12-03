"""Test doubles for code-mode: a recording PluginContext and fake tools in the real Hermes registry.

Fake tools go into the real ``tools.registry.registry`` (and are removed again) rather than into a
stand-in registry, so the SDK, the bridge and ``handle_function_call`` meet the real lookup rules.
"""

from __future__ import annotations

import json
from typing import Any, Callable


class FakeContext:
    """The PluginContext subset code-mode registers through; every call is recorded."""

    def __init__(self, settings: dict | None = None):
        self.settings = dict(settings or {})
        self.tools: dict[str, dict] = {}
        self.sections: dict[str, Any] = {}
        self.cli: dict[str, dict] = {}
        self.hooks: list[tuple[str, Callable]] = []
        self.unload: list[Callable] = []

    def on_unload(self, callback: Callable) -> None:
        self.unload.append(callback)

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Callable, **kw: Any) -> Any:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kw}
        return self.tools[name]  # stock returns a registration handle; None means refused

    def register_system_prompt_section(self, id: str, content: Any, **kw: Any) -> None:
        self.sections[id] = content

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn: Callable | None = None,
                             description: str = "") -> None:
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}

    def register_hook(self, hook_name: str, callback: Callable, **kw: Any) -> None:
        self.hooks.append((hook_name, callback))

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)


class FakeTools:
    """Registers fake tools in the real Hermes registry and records every call they receive."""

    def __init__(self, toolset: str = "cm-fake"):
        from tools.registry import registry

        self.registry, self.toolset = registry, toolset
        self.names: list[str] = []
        self.calls: list[dict] = []

    def add(self, name: str, fn: Callable[[dict], Any], props: dict | None = None,
            required: list | None = None, description: str = "") -> None:
        schema = {"name": name, "description": description or "Fake tool %s." % name,
                  "parameters": {"type": "object", "properties": props or {}, "required": required or []}}

        def handler(args: dict, **kw: Any) -> str:
            self.calls.append({"name": name, "args": dict(args or {}), **kw})
            out = fn(dict(args or {}))
            return out if isinstance(out, str) else json.dumps(out)

        self.registry.register(name=name, toolset=self.toolset, schema=schema, handler=handler,
                               description=schema["description"])
        self.names.append(name)

    def close(self) -> None:
        for name in self.names:
            self.registry.deregister(name)
        self.names.clear()
