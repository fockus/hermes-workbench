"""Drives the code-mode plugin through Hermes the way a session does (contract checkers, spec Task 1).

Product surface the checkers rely on: design.md § Interfaces plus these conventions.
1. ``codemode.register(ctx)`` registers the ``codemode`` tool through ``ctx.register_tool``. Its handler
   takes ``({"code": <script>}, session_id=..., task_id=...)`` (sync, or returning an awaitable) and
   returns a JSON object string with the ScriptResult fields ``result_json``, ``logs``, ``metrics``,
   ``error`` and ``spill_paths``.
2. Settings come from ``ctx.get_config``: ``mode`` (``on`` by default, or ``only``) and ``exposure``
   (``{tool: direct|code|deferred|hidden}``).
3. ``ctx.register_cli_command("codemode", ...)`` serves ``doctor``, ``eval`` and ``patch``. Doctor prints
   ``mode: <mode>``, the install command when pydantic-monty is missing or of another version, and
   the ``tools.tool_search.defer: [...]`` setting on one line.
4. The SDK reads ``tools.registry.registry`` and ``hermes_cli.plugins.get_plugin_commands()``. Nested
   tool calls go through ``model_tools.handle_function_call`` (module attribute, looked up per call)
   with the codemode session id. Spill files go through ``compaction.plugin.spill.write``.
5. Script names: ``tools.<name>``; ``mcp.<server>.<tool>`` for the registry tool ``mcp_<server>_<tool>``
   of toolset ``mcp-<server>``; ``commands.<name with - as _>(raw_args)``; ``ALL_TOOLS`` (qualified
   names); ``search_tools(query)`` (qualified names or dicts with ``name``); ``describe_tool(qualified)``
   gives a stub ``async def <name>(<param>: <type>, ...) -> <Return>:``. A direct-only tool called from
   code raises an error containing ``call it directly``.
6. A first-line pragma ``# codemode: seconds=<n> calls=<n>`` sets the script limits.
7. ``codemode.register_result_schema(tool, json_schema)`` declares a result schema;
   ``codemode.register_tool_filter(fn)`` registers ``fn(session_id=..., tools=[...]) -> list``.
8. ``codemode.deps.DEPS_ROOT`` is the folder holding the ``cp<XY>`` dependency folders, read at
   register time; ``codemode.executor.SUSPENSION_BUDGET`` is the suspensions one session REPL takes
   before it is renewed.
Phase 2 surfaces are named in the probes that use them (cm_probe_modes.py, cm_probe_ops.py).
"""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import sys
import threading
import time
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from cm_contract_ctx import Ctx, call_handler, fire  # noqa: F401  (re-exported for the probes)
from cm_contract_support import breach, prerequisite

REPO = Path(__file__).resolve().parents[3]
DEPS_DIR = REPO / "codemode" / ".deps" / ("cp%d%d" % sys.version_info[:2])


def make_env(tmp_path: Path, monkeypatch) -> SimpleNamespace:
    """Temporary HOME, HERMES_HOME and cwd; warnings of every logger are collected."""
    env = SimpleNamespace(root=tmp_path, home=tmp_path / "home", hermes_home=tmp_path / "hermes",
                          project=tmp_path / "project", warnings=[])
    for path in (env.home, env.hermes_home, env.project):
        path.mkdir()
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setenv("HERMES_HOME", str(env.hermes_home))
    monkeypatch.chdir(env.project)

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            env.warnings.append(record.getMessage())

    monkeypatch.setattr(logging.root, "handlers", [*logging.root.handlers, Collect(logging.WARNING)])
    monkeypatch.setattr(logging.root, "level", logging.WARNING)
    monkeypatch.setattr(warnings, "showwarning", lambda msg, *a, **k: env.warnings.append(str(msg)))
    return env


def import_product(req: str, module: str = "codemode", fresh: bool = True):
    """Import a product module; its absence breaches ``req``, any other ImportError propagates."""
    if fresh:
        for name in [m for m in sys.modules if m == "codemode" or m.startswith("codemode.")]:
            del sys.modules[name]
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        missing = getattr(exc, "name", None) or ""
        if missing == "codemode" or missing.startswith("codemode."):
            breach(req, "%s is not importable (%r)" % (module, exc))
        raise


def load(req: str, settings: dict | None = None, install: bool = False, needs_deps: bool = True,
         prepare: Callable[[Any], None] | None = None) -> Ctx:
    """Register the real plugin into a recording context, as Hermes does at session start.

    ``prepare(module)`` runs after the import and before ``register`` (fake dependency folders,
    result schemas declared by other plugins)."""
    plugin = import_product(req)
    if needs_deps and not DEPS_DIR.is_dir():
        prerequisite("%s is missing: run `bash scripts/codemode-deps.sh hermes`" % DEPS_DIR)
    if prepare is not None:
        prepare(plugin)
    ctx = Ctx(settings, install)
    plugin.register(ctx)
    return ctx


def product_attr(req: str, module: Any, name: str) -> Any:
    """A product function the convention names; its absence breaches ``req``."""
    found = getattr(module, name, None)
    if found is None:
        breach(req, "%s.%s does not exist" % (module.__name__, name))
    return found


class Bench:
    """Fake tools in the real Hermes registry plus recorders on the Hermes hook seams."""

    def __init__(self, monkeypatch):
        import model_tools  # noqa: F401  (discovers the built-in tools)
        from tools.registry import registry

        self.mp, self.registry = monkeypatch, registry
        self.added: list[str] = []
        self.calls: list[dict] = []
        self.hooked: list[tuple[str, Any]] = []
        self.active = self.peak = 0
        self.lock = threading.Lock()
        for name in ("execute_code", "read_file", "patch", "write_file", "terminal", "clarify"):
            if registry.get_entry(name) is None:
                prerequisite("the Hermes tool %s is not registered" % name)

    def handler(self, name: str, fn: Callable[[dict], Any], delay: float = 0.0) -> Callable:
        def run(args: dict, **kw: Any) -> str:
            call = {"name": name, "args": dict(args or {}), "session": kw.get("session_id"), "start": time.monotonic()}
            with self.lock:
                self.calls.append(call)
                self.active += 1
                self.peak = max(self.peak, self.active)
            try:
                if delay:
                    time.sleep(delay)
                out = fn(dict(args or {}))
            finally:
                with self.lock:
                    self.active -= 1
                call["end"] = time.monotonic()
            return out if isinstance(out, str) else json.dumps(out)

        return run

    def add(self, name: str, fn: Callable[[dict], Any], props: dict | None = None, toolset: str = "cm-contract",
            description: str = "", delay: float = 0.0, required: list | None = None) -> None:
        schema = {"name": name, "description": description or "Contract fake tool %s." % name,
                  "parameters": {"type": "object", "properties": props or {}, "required": required or []}}
        self.registry.register(name=name, toolset=toolset, schema=schema, handler=self.handler(name, fn, delay),
                               description=schema["description"])
        self.added.append(name)

    def override(self, name: str, fn: Callable[[dict], Any], delay: float = 0.0) -> None:
        entry = self.registry.get_entry(name)
        self.mp.setattr(entry, "handler", self.handler(name, fn, delay))
        self.mp.setattr(entry, "is_async", False)

    def executed(self, name: str | None = None) -> list[dict]:
        return [c for c in self.calls if name is None or c["name"] == name]

    def record_pre_hooks(self, block: Callable[[str, dict], str | None] | None = None) -> None:
        """Stand in for Hermes' pre_tool_call dispatch: log every call; ``block`` may wait and deny."""
        import hermes_cli.plugins as plugins

        def dispatch(tool_name: str, args: dict | None, **kw: Any):
            self.hooked.append((tool_name, kw.get("session_id")))
            return ((block(tool_name, dict(args or {})) if block else None), None)

        self.mp.setattr(plugins, "_dispatch_pre_tool_call_hooks", dispatch)

    def transform_results(self, fn: Callable[[str, str], str | None]) -> None:
        """Stand in for the transform_tool_result hook listeners."""
        import hermes_cli.lifecycle as lifecycle

        has_hook, invoke_hook = lifecycle.has_hook, lifecycle.invoke_hook
        self.mp.setattr(lifecycle, "has_hook", lambda name: name == "transform_tool_result" or has_hook(name))

        def invoke(name: str, **kw: Any):
            if name == "transform_tool_result":
                out = fn(kw.get("tool_name"), kw.get("result"))
                return [out] if out is not None else []
            return invoke_hook(name, **kw)

        self.mp.setattr(lifecycle, "invoke_hook", invoke)

    def plugin_commands(self, commands: dict[str, Callable[[str], str]]) -> None:
        import hermes_cli.plugins as plugins

        table = {name: {"handler": fn, "description": "Contract command %s" % name, "plugin": "contract"}
                 for name, fn in commands.items()}
        self.mp.setattr(plugins, "get_plugin_commands", lambda: table)
        self.mp.setattr(plugins, "get_plugin_command_handler", lambda name: (table.get(name) or {}).get("handler"))

    def close(self) -> None:
        for name in self.added:
            self.registry.deregister(name)
        self.added.clear()


@contextlib.contextmanager
def bench(tmp_path: Path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    b = Bench(monkeypatch)
    b.env = env
    ctxs: list[Ctx] = []
    b.track = ctxs.append
    try:
        yield b
    finally:
        for ctx in ctxs:
            ctx.close()
        b.close()


def plugin(b: Bench, req: str, **kw: Any) -> Ctx:
    ctx = load(req, **kw)
    b.track(ctx)
    return ctx


def threaded(fn: Callable[[], Any]) -> SimpleNamespace:
    box = SimpleNamespace(value=None, error=None, done=threading.Event())

    def run() -> None:
        try:
            box.value = fn()
        except BaseException as exc:  # reported by the probe that waits on it
            box.error = exc
        finally:
            box.done.set()

    box.thread = threading.Thread(target=run, daemon=True)
    box.thread.start()
    return box
