"""Shared harness of the hermes-subagents contract checkers (spec Task 1).

A checker drives the plugin only through what it registers with Hermes, in the order stock Hermes
uses (pre_tool_call on delegate_task -> provider.route_task -> subagent_start -> the child's own
pre_tool_call), plus the module interfaces the spec names. Conventions every implementation must
meet, beyond the spec text:

* plugin settings come from ``ctx.get_config(key)``; ``orchestrator_mode`` is strict|balanced|off;
* a child is identified by the ``session_id`` its tool calls carry (``child_session_id`` of
  ``subagent_start``); an agent type may spawn when its ``tools`` are unrestricted or list
  ``delegate_task``;
* ``subagents.orchestrator.render_soul_brick() -> str``; ``subagents.results.shorten_result(entry)
  -> str``; ``subagents.limiter.get_limiter()`` returns the process limiter with
  ``acquire(agent_id, *, provider, root_task) -> "running"|"queued"|"refused"`` and
  ``release(agent_id) -> list[str]`` (ids started from the queue);
* delivery to an agent goes through stock ``tools.delegate_tool.delegate_task(action=steer|continue)``;
* ``codemode.register_tool_filter(fn)`` filters are called as ``fn(session_id=..., tools=[...])``.

A failure of the requirement raises ``AssertionError("REQ-NNN violated: ...")`` - the signature the
contract gate matches. Anything else (a broken checker, a missing runtime) propagates unchanged.
"""

from __future__ import annotations

import importlib
import inspect
import logging
import os
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

CFG = {"backend": "subagents", "max_spawn_depth": 5}


def violated(req: str, reason: str) -> None:
    raise AssertionError("%s violated: %s" % (req, reason))


def require(req: str, condition: Any, reason: str) -> None:
    if not condition:
        violated(req, reason)


@dataclass
class Env:
    root: Path
    home: Path
    hermes_home: Path
    project: Path
    warnings: list = field(default_factory=list)

    @property
    def bank(self) -> Path:
        return self.project / ".memory-bank"

    def warned(self, *needles: str) -> bool:
        text = "\n".join(self.warnings).lower()
        return any(n.lower() in text for n in needles)


class _Collect(logging.Handler):
    def __init__(self, sink: list):
        super().__init__(logging.WARNING)
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self.sink.append(record.getMessage())


def make_env(tmp_path: Path, monkeypatch) -> Env:
    """Temporary HOME, HERMES_HOME and project (cwd); warnings of any logger are collected."""
    env = Env(tmp_path, tmp_path / "home", tmp_path / "hermes", tmp_path / "project")
    for path in (env.home, env.hermes_home, env.project):
        path.mkdir(mode=0o755)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setenv("HERMES_HOME", str(env.hermes_home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.chdir(env.project)
    monkeypatch.setattr(logging.root, "handlers", [*logging.root.handlers, _Collect(env.warnings)])
    monkeypatch.setattr(logging.root, "level", logging.WARNING)
    monkeypatch.setattr(warnings, "showwarning", lambda msg, *a, **k: env.warnings.append(str(msg)))
    return env


def write_agent(folder: Path, name: str, body: str, **front: Any) -> Path:
    """A Claude Code agent file: YAML frontmatter + markdown body."""
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", "name: %s" % name, "description: %s agent" % name]
    for key, value in front.items():
        lines.append("%s: %s" % (key, ", ".join(value) if isinstance(value, list) else value))
    path = folder / ("%s.md" % name)
    path.write_text("\n".join([*lines, "---", body, ""]), encoding="utf-8")
    return path


# ── the registration surface ────────────────────────────────────────────────


class RecordingContext:
    """The PluginContext subset a plugin registers through, recorded instead of installed."""

    def __init__(self, settings: dict | None = None, cwd: Path | None = None):
        self.plugin_id = "subagents"
        self.profile_name = "default"
        self.settings = dict(settings or {})
        self.cwd = cwd
        self.hooks: dict[str, list] = {}
        self.tools: dict[str, SimpleNamespace] = {}
        self.commands: dict[str, Callable] = {}
        self.cli: dict[str, SimpleNamespace] = {}
        self.providers: list = []
        self.injected: list = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def has_plugin(self, plugin_id: str) -> bool:
        return False

    def session_cwd(self) -> str:
        return str(self.cwd or os.getcwd())

    def on_unload(self, callback: Callable) -> None:
        return None

    def register_hook(self, hook_name: str, callback: Callable, **_: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Callable, **kw: Any) -> None:
        self.tools[name] = SimpleNamespace(name=name, toolset=toolset, schema=schema, handler=handler, **kw)

    def register_command(self, name: str, handler: Callable, description: str = "", **_: Any) -> None:
        self.commands[name.lstrip("/")] = handler

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn=None, **_: Any):
        self.cli[name] = SimpleNamespace(setup_fn=setup_fn, handler_fn=handler_fn)

    def register_delegation_provider(self, provider: Any) -> None:
        self.providers.append(provider)

    def inject_message(self, content: str, role: str = "user", **kw: Any) -> bool:
        self.injected.append((content, role, kw))
        return True


@dataclass
class Surface:
    ctx: RecordingContext
    module: Callable[[str], Any]

    @property
    def registered(self) -> int:
        c = self.ctx
        return sum(map(len, (c.hooks, c.tools, c.commands, c.cli, c.providers)))

    def provider(self, req: str):
        found = [p for p in self.ctx.providers if getattr(p, "name", None) == "subagents"]
        require(req, len(found) == 1, "no single delegation provider named `subagents` is registered")
        return found[0]

    def fire(self, hook: str, **payload: Any) -> list:
        out = []
        for cb in self.ctx.hooks.get(hook, []):
            result = cb(**_narrow(cb, payload))
            if result is not None:
                out.append(result)
        return out


def _narrow(cb: Callable, payload: dict) -> dict:
    """Hermes passes **kwargs callbacks everything and narrow ones only what they declare."""
    params = inspect.signature(cb).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(payload)
    return {k: v for k, v in payload.items() if k in params}


def product_loader(env: Env, req: str) -> Callable[..., Surface]:
    """``load(settings=None, fresh=False)`` registers the real plugin into a recording context."""

    def module(name: str):
        try:
            return importlib.import_module("subagents.%s" % name)
        except ImportError as exc:
            violated(req, "subagents.%s is not importable (%r)" % (name, exc))

    def load(settings: dict | None = None, fresh: bool = False) -> Surface:
        if fresh:
            for mod in [m for m in sys.modules if m == "subagents" or m.startswith("subagents.")]:
                del sys.modules[mod]
        try:
            plugin = importlib.import_module("subagents")
        except ImportError as exc:
            if (getattr(exc, "name", "") or "").split(".")[0] == "subagents":
                violated(req, "the subagents plugin is not loadable (%r)" % exc)
            raise
        # tests/subagents on sys.path makes a bare namespace package; a real plugin is a regular one.
        require(req, getattr(plugin, "__file__", None),
                "the subagents plugin is not loadable (no subagents/__init__.py)")
        require(req, callable(getattr(plugin, "register", None)), "subagents has no register(ctx)")
        ctx = RecordingContext(settings, env.project)
        plugin.register(ctx)
        return Surface(ctx, module)

    return load


def run_checker(check: Callable, req: str, tmp_path: Path, monkeypatch) -> None:
    """What a check_*.py test does: a fresh environment, the real plugin, one requirement."""
    env = make_env(tmp_path, monkeypatch)
    check(product_loader(env, req), env, monkeypatch)
