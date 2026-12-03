"""Shared harness of the workflow-engine contract checkers (spec Task 1).

A checker drives the plugin only through what design.md names: ``register(ctx)`` (tool ``workflow``,
the ``/workflow`` and saved-workflow commands, the ``hermes workflow`` CLI, ``pre_llm_call`` and
``on_session_start`` hooks), ``workflows.engine.WorkflowEngine`` with ``available()``, ``run(...)``,
``resume(run_id)`` and its ``AgentHost`` seam, the files ``runner/main.mjs`` and
``vendor/pi-subagents/`` of the plugin folder, and ``$HERMES_HOME/workflows/runs/<run>/``.
Conventions every implementation must meet, beyond the spec text:

* ``WorkflowEngine(host=None)``; ``host`` is an ``AgentHost``, ``None`` means the Hermes agent host
  (agents through ``subagents.api.SubagentsAPI``). ``AgentHost`` results mirror the vendored runtime:
  ``spawn``/``resume`` return ``{ok, text, error?, skipped?, tokens?}`` (a schema answer is JSON text),
  ``gate`` returns ``{ok, output}``, ``load`` returns ``{ok, script}`` or ``{ok: False, message}``;
* a run folder holds ``script*`` (the executed source), ``journal.jsonl`` (the vendored runtime's
  ``WorkflowJournalEntry`` lines: index, key, ok, text) and ``result.json``, which carries the script's
  return value and the Mermaid diagram as one string value starting with ``flowchart`` or ``graph``;
  a run without ``result.json`` is unfinished;
* the ``workflow`` tool takes ``script`` (source), ``name`` (saved workflow), ``task`` (a request
  without a named pattern), ``args`` and ``approved``; its handler is called the way Hermes dispatches
  tools (``handler(args, task_id=, session_id=, conversation_id=, user_task=)``, narrowed to the keywords a
  handler declares, a coroutine handler awaited);
* ``/workflow list|show <run>|stop <run>|skip <run> <label>|resume <run>``; a saved workflow ``x``
  registers ``/x``; the CLI ``hermes workflow`` has ``list`` and ``show <run>``;
* the uc socket is the one socket file under ``$HERMES_HOME`` after ``on_session_start``; it takes one
  JSON line ``{"op": "run", "script": ..., "args": ...}`` and answers one JSON line; its owner is
  ``os.getuid()`` of the plugin process and the peer uid comes from the kernel;
* the idle stop measures time with ``time.monotonic()`` (or ``time.time()``) of the plugin process;
* evaluate takes ``args.max_iterations`` and ``args.threshold`` with scores on a 0..1 scale.

A failure of the requirement raises ``AssertionError("REQ-NNN violated: ...")``, the signature the
contract gate matches. Anything else (a broken checker, a missing runtime) propagates unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import inspect
import io
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[3]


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

    @property
    def runs(self) -> Path:
        return self.hermes_home / "workflows" / "runs"


def make_env(tmp_path: Path, monkeypatch) -> Env:
    """Temporary HOME, HERMES_HOME and project (the cwd)."""
    env = Env(tmp_path, tmp_path / "home", tmp_path / "hermes", tmp_path / "project")
    for path in (env.home, env.hermes_home, env.project):
        path.mkdir(mode=0o755)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setenv("HERMES_HOME", str(env.hermes_home))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(env.project)
    return env


# ── the registration surface ────────────────────────────────────────────────


class Card:
    """A ``post_message`` handle: every update is recorded with its time."""

    def __init__(self, log: list, text: str):
        self.log, self.ok, self.error = log, True, None
        log.append(("post", time.perf_counter(), text))

    def edit(self, text: str) -> "Card":
        self.log.append(("edit", time.perf_counter(), text))
        return self


class RecordingContext:
    """The PluginContext subset the plugin registers through, recorded instead of installed."""

    def __init__(self, settings: dict | None = None, cwd: Path | None = None):
        self.plugin_id, self.profile_name = "workflows", "default"
        self.settings, self.cwd = dict(settings or {}), cwd
        self.hooks: dict[str, list] = {}
        self.tools: dict[str, SimpleNamespace] = {}
        self.commands: dict[str, Callable] = {}
        self.cli: dict[str, SimpleNamespace] = {}
        self.cards: list = []
        self.questions: list = []
        self.answer: str | None = None
        self.cron: Any = None
        self.unload: list = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def session_cwd(self) -> str:
        return str(self.cwd or os.getcwd())

    def session_surface(self) -> str:
        return "telegram"

    def on_unload(self, callback: Callable) -> None:
        self.unload.append(callback)

    def register_hook(self, hook_name: str, callback: Callable, **_: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Callable, **kw: Any) -> None:
        self.tools[name] = SimpleNamespace(name=name, toolset=toolset, schema=schema, handler=handler, **kw)

    def register_command(self, name: str, handler: Callable, description: str = "", **_: Any) -> None:
        self.commands[name.lstrip("/").lower()] = handler

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn=None, **_: Any):
        self.cli[name] = SimpleNamespace(setup_fn=setup_fn, handler_fn=handler_fn)

    def post_message(self, text: str) -> Card:
        return Card(self.cards, text)

    def ask_choice(self, question: str, choices: list) -> str | None:
        self.questions.append((question, choices))
        return self.answer

    def current_cron_execution(self) -> Any:
        return self.cron

    def dispatch_tool(self, tool_name: str, args: dict, **kw: Any) -> str:
        return self.call_tool(tool_name, args, **kw)

    def call_tool(self, tool_name: str, args: dict, session: str = "s1", user_task: str = "") -> str:
        handler = self.tools[tool_name].handler
        out = _awaited(handler(dict(args), **_narrow(handler, {
            "task_id": session, "session_id": session, "conversation_id": session, "user_task": user_task})))
        return out if isinstance(out, str) else json.dumps(out, default=str)


def _awaited(out: Any) -> Any:
    """Hermes bridges an async tool or command handler to a result."""
    return asyncio.run(out) if inspect.iscoroutine(out) else out


def _narrow(cb: Callable, payload: dict) -> dict:
    """Hermes passes **kwargs callbacks everything and narrow ones only what they declare."""
    params = inspect.signature(cb).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(payload)
    return {k: v for k, v in payload.items() if k in params}


@dataclass
class Surface:
    ctx: RecordingContext

    def fire(self, hook: str, **payload: Any) -> list:
        return [cb(**_narrow(cb, payload)) for cb in self.ctx.hooks.get(hook, [])]

    def user_turn(self, message: str, session: str = "s1") -> None:
        self.fire("pre_llm_call", session_id=session, user_message=message, conversation_history=[],
                  is_first_turn=False, model="m", platform="telegram", sender_id="u1")

    def command(self, req: str, name: str, raw: str = "", session: str = "s1") -> str:
        handler = self.ctx.commands.get(name)
        require(req, handler, "no /%s command is registered" % name)
        out = _awaited(handler(raw, **_narrow(handler, {"session_id": session})))
        return "" if out is None else str(out)

    def cli(self, req: str, *argv: str) -> str:
        import argparse

        entry = self.ctx.cli.get("workflow")
        require(req, entry, "no `hermes workflow` CLI command is registered")
        parser = argparse.ArgumentParser(prog="hermes workflow")
        entry.setup_fn(parser)
        ns = parser.parse_args(list(argv))
        fn = entry.handler_fn or getattr(ns, "func", None)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = fn(ns) if fn else None
        return buf.getvalue() + ("" if out is None or isinstance(out, int) else str(out))


@dataclass
class Plugin:
    """What a check loads: the plugin folder, an engine factory and the registration."""

    root: Path
    make_engine: Callable[[Any], Any]
    make_surface: Callable[[dict | None], Surface]

    def engine(self, host: Any = None):
        return self.make_engine(host)

    def register(self, settings: dict | None = None) -> Surface:
        return self.make_surface(settings)


def product_loader(env: Env, req: str, root: Path = REPO) -> Callable[[], Plugin]:
    """The plugin of ``root``/workflows; a ``workflows`` package found elsewhere is not the product."""
    init = (root / "workflows" / "__init__.py").resolve()

    def load() -> Plugin:
        require(req, init.is_file(), "the workflows plugin is not loadable (no workflows/__init__.py)")
        for mod in [m for m in sys.modules if m == "workflows" or m.startswith("workflows.")]:
            del sys.modules[mod]
        spec = importlib.util.find_spec("workflows")
        require(req, spec and spec.origin and Path(spec.origin).resolve() == init,
                "the workflows plugin is not loadable from %s (found %r)" % (init, spec and spec.origin))
        try:
            plugin = importlib.import_module("workflows")
        except ImportError as exc:
            if (getattr(exc, "name", "") or "").split(".")[0] == "workflows":
                violated(req, "the workflows plugin is not loadable (%r)" % exc)
            raise
        require(req, getattr(plugin, "__file__", None) and Path(plugin.__file__).resolve() == init,
                "the workflows plugin is not loadable from %s (imported %r)" % (init, getattr(plugin, "__file__", None)))

        def make_engine(host):
            try:
                engine = importlib.import_module("workflows.engine")
            except ImportError as exc:
                violated(req, "workflows.engine is not importable (%r)" % exc)
            require(req, hasattr(engine, "WorkflowEngine"), "workflows.engine has no WorkflowEngine")
            return engine.WorkflowEngine(host=host)

        def make_surface(settings):
            require(req, callable(getattr(plugin, "register", None)), "workflows has no register(ctx)")
            ctx = RecordingContext(settings, env.project)
            plugin.register(ctx)
            return Surface(ctx)

        return Plugin(Path(plugin.__file__).parent, make_engine, make_surface)

    return load


def run_checker(check: Callable, req: str, tmp_path: Path, monkeypatch) -> None:
    """What a check_*.py test does: a fresh environment, the real plugin, one requirement."""
    from wf_contract_run import reap_runners

    env = make_env(tmp_path, monkeypatch)
    try:
        check(product_loader(env, req), env, monkeypatch)
    finally:
        reap_runners()
