"""Shared harness of the kanban-heartbeat contract checkers (spec Task 1).

A checker drives the plugin only through what design.md names: ``register(ctx)`` with the
``heartbeat tick|install|status`` CLI command and the ``/kanban-ask`` command, ``heartbeat.api.
register_owner``, the stock kanban boards, the stock cron jobs and the files under a temporary
HERMES_HOME (``heartbeat/tick.lock``, ``heartbeat/heartbeat.db`` with its ``journal`` table).
Conventions every implementation must meet, beyond the spec text:

* the clock is ``time.time()`` (local time through ``time.localtime``/``datetime.now``); the checks
  freeze and move it;
* ``ctx.get_config("policy")`` holds rows ``{finding kind: action}`` merged over the shipped
  ``policy.yaml``; a row set to None leaves that kind unclassified; kinds the checks use are the stock
  diagnostic kinds (``stranded_in_ready``, ``block_unblock_cycling``, ``stale_running``);
* detection runs the stock ``kanban_diagnostics.compute_task_diagnostics`` per task (looked up on the
  module at call time); the fingerprint is taken from the task and events read for that call;
* a stock profile worker is nudged with a ``[heartbeat]`` comment (plus ``reclaim_task``);
* a question line printed by ``tick`` names the task (id or title) and ``/kanban-ask <qid>``;
  ``/kanban-ask <qid>`` asks through ``ctx.ask_choice``; ``/kanban-ask <qid> answer <text>`` answers;
* an owner's ``lane_match`` is a glob over the lane (the assignee); an ultracode lane is one whose name
  starts with ``ultracode``; an owner call is bounded by ``ctx.get_config("owner_timeout")`` seconds,
  default 30;
* the supervisor step runs through ``harnessrunner.Runner().run_step(StepSpec)``; its answer is the
  ``structured`` object holding the item list ``{task_id, action, message, reason}``.

A failure of the requirement raises ``AssertionError("REQ-NNN violated: ...")`` - the signature the
contract gate matches. Anything else (a broken checker, a missing runtime) propagates unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as _dt
import importlib
import io
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

_REAL_TIME, _REAL_LOCALTIME, _REAL_STRFTIME = time.time, time.localtime, time.strftime
_REAL_DATETIME = _dt.datetime


def violated(req: str, reason: str) -> None:
    raise AssertionError("%s violated: %s" % (req, reason))


def require(req: str, condition: Any, reason: str) -> None:
    if not condition:
        violated(req, reason)


class Clock:
    """The frozen wall clock every check moves explicitly."""

    def __init__(self, monkeypatch, start: float):
        self.now = float(start)
        clock = self

        class FrozenDatetime(_REAL_DATETIME):
            @classmethod
            def now(cls, tz=None):
                return _REAL_DATETIME.fromtimestamp(clock.now, tz)

            @classmethod
            def today(cls):
                return _REAL_DATETIME.fromtimestamp(clock.now)

        monkeypatch.setattr(time, "time", lambda: clock.now)
        monkeypatch.setattr(time, "localtime", lambda secs=None: _REAL_LOCALTIME(clock.now if secs is None else secs))
        monkeypatch.setattr(time, "strftime", lambda fmt, t=None: _REAL_STRFTIME(fmt, t or _REAL_LOCALTIME(clock.now)))
        monkeypatch.setattr(_dt, "datetime", FrozenDatetime)

    def at(self, day: int, hour: int, minute: int = 0) -> float:
        """Move to a local wall time (day 0 = the base day); returns the epoch."""
        self.now = time.mktime((2026, 11, 20 + day, hour, minute, 0, 0, 0, -1))
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@dataclass
class Env:
    root: Path
    home: Path
    hermes_home: Path
    project: Path
    clock: Clock = None
    notes: list = field(default_factory=list)

    @property
    def state(self) -> Path:
        return self.hermes_home / "heartbeat"


def make_env(tmp_path: Path, monkeypatch) -> Env:
    """Temporary HOME, HERMES_HOME (also the kanban home) and project (cwd); a frozen clock at noon."""
    env = Env(tmp_path, tmp_path / "home", tmp_path / "hermes", tmp_path / "project")
    for path in (env.home, env.hermes_home, env.project):
        path.mkdir(mode=0o755)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setenv("HERMES_HOME", str(env.hermes_home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(env.hermes_home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.chdir(env.project)
    env.clock = Clock(monkeypatch, 0)
    env.clock.at(0, 12)
    return env


class RecordingContext:
    """The PluginContext subset the plugin registers through, recorded instead of installed."""

    def __init__(self, settings: dict | None = None):
        self.plugin_id = "heartbeat"
        self.profile_name = "default"
        self.settings = dict(settings or {})
        self.hooks: dict[str, list] = {}
        self.commands: dict[str, Callable] = {}
        self.cli: dict[str, SimpleNamespace] = {}
        self.answers: list = []
        self.asked: list = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def has_plugin(self, plugin_id: str) -> bool:
        return False

    def on_unload(self, callback: Callable) -> None:
        return None

    def register_hook(self, hook_name: str, callback: Callable, **_: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_tool(self, *args: Any, **kwargs: Any) -> None:
        return None

    def register_command(self, name: str, handler: Callable, description: str = "", **_: Any) -> None:
        self.commands[name.lower().strip().lstrip("/")] = handler

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn=None, **_: Any):
        self.cli[name] = SimpleNamespace(setup_fn=setup_fn, handler_fn=handler_fn)

    def ask_choice(self, question: str, choices: list) -> str | None:
        self.asked.append((question, list(choices)))
        return self.answers.pop(0) if self.answers else None

    def redact_text(self, text: str, *, force: bool = False) -> str:
        from agent.redact import redact_sensitive_text

        return redact_sensitive_text(text, force=True, file_read=True, secret_file=True,
                                     redact_url_credentials=True)


@dataclass
class Surface:
    ctx: RecordingContext
    module: Callable[[str], Any]
    req: str

    def cli(self, *argv: str) -> str:
        """``hermes heartbeat <argv>`` as stock main.py wires a plugin CLI command; returns stdout."""
        entry = self.ctx.cli.get("heartbeat")
        require(self.req, entry is not None, "no `heartbeat` CLI command is registered")
        parser = argparse.ArgumentParser(prog="hermes heartbeat")
        entry.setup_fn(parser)
        if entry.handler_fn is not None:
            parser.set_defaults(func=entry.handler_fn)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                args = parser.parse_args(list(argv))
                require(self.req, callable(getattr(args, "func", None)), "`heartbeat %s` has no handler" % " ".join(argv))
                args.func(args)
            except SystemExit as exc:
                require(self.req, exc.code in (0, None), "`heartbeat %s` exited %r" % (" ".join(argv), exc.code))
        return out.getvalue()

    def tick(self) -> str:
        return self.cli("tick")

    def command(self, raw: str, *answers: str) -> str:
        """``/kanban-ask <raw>``; ``answers`` are what ``ask_choice`` returns, in order."""
        handler = self.ctx.commands.get("kanban-ask")
        require(self.req, handler is not None, "no `/kanban-ask` command is registered")
        self.ctx.answers[:] = list(answers)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = handler(raw)
            if asyncio.iscoroutine(result):
                result = asyncio.run(result)
        return "%s\n%s" % (out.getvalue(), result or "")

    def journal_rows(self, env: Env) -> int:
        path = env.state / "heartbeat.db"
        require(self.req, path.is_file(), "no store at HERMES_HOME/heartbeat/heartbeat.db")
        with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % path, uri=True)) as conn:
            try:
                return int(conn.execute("SELECT count(*) FROM journal").fetchone()[0])
            except sqlite3.Error as exc:
                violated(self.req, "the store has no readable journal table (%s)" % exc)


def product_loader(env: Env, req: str) -> Callable[..., Surface]:
    """``load(settings=None)`` registers the real plugin, freshly imported, into a recording context."""

    def module(name: str):
        try:
            return importlib.import_module("heartbeat.%s" % name)
        except ImportError as exc:
            violated(req, "heartbeat.%s is not importable (%r)" % (name, exc))

    def load(settings: dict | None = None) -> Surface:
        for mod in [m for m in sys.modules if m == "heartbeat" or m.startswith("heartbeat.")]:
            if sys.modules[mod] is not None:
                del sys.modules[mod]
        try:
            plugin = importlib.import_module("heartbeat")
        except ImportError as exc:
            if (getattr(exc, "name", "") or "heartbeat").split(".")[0] == "heartbeat":
                violated(req, "the heartbeat plugin is not loadable (%r)" % exc)
            raise
        # a helper folder on sys.path can make a bare namespace package; the real plugin is a regular one
        require(req, getattr(plugin, "__file__", None), "the heartbeat plugin is not loadable (no heartbeat/__init__.py)")
        require(req, callable(getattr(plugin, "register", None)), "heartbeat has no register(ctx)")
        ctx = RecordingContext(settings)
        plugin.register(ctx)
        return Surface(ctx, module, req)

    return load


def run_checker(check: Callable, req: str, tmp_path: Path, monkeypatch) -> None:
    """What a check_kh_*.py test does: a fresh environment, the real plugin, one requirement."""
    env = make_env(tmp_path, monkeypatch)
    check(product_loader(env, req), env, monkeypatch)


def model_modules() -> list[str]:
    """Model clients a tick must never import (REQ-001)."""
    prefixes = ("openai", "anthropic", "litellm", "google.genai", "run_agent", "agent.auxiliary_client",
                "agent.anthropic_adapter", "agent.bedrock_adapter", "agent.codex_runtime")
    return [m for m in sys.modules if any(m == p or m.startswith(p + ".") for p in prefixes)]


def lock_env_path(env: Env) -> str:
    return os.fspath(env.state / "tick.lock")
