"""Shared harness of the soul-composer contract checkers (spec Task 1).

A checker drives the plugin only through what it registers with Hermes and through files under a
temporary HOME (``$HOME/.hermes`` = HERMES_HOME of the main profile). Conventions every implementation
must meet beyond the spec text are the decisions of ``soulcomposer/SPIKE.md`` § 7:

* ``soulcomposer.register(ctx)`` registers ``ctx.register_cli_command("soul", help, setup_fn, handler_fn)``;
  the harness mounts it the way ``hermes_cli/main.py:3054-3064`` does and calls ``args.func(args)``;
  an int return (or ``SystemExit``) is the exit code;
* ``ctx.register_hook("on_session_start", fn)`` builds in the main profile (HERMES_HOME = ``~/.hermes``);
* ``team.yaml`` is ``members:`` of ``{profile, role, zone, reports_to?, host, bricks}``; the same ordered
  bricks are also written to ``recipes/<profile>.yaml``; brick ``<name>`` = ``bricks/<name>.md``,
  ``provider:<plugin>``, ``team`` = the Team block;
* a provider plugin is the module Hermes' loader made, ``hermes_plugins.<slug>``, with ``render_soul_brick()``;
* this machine's host is ``socket.gethostname()`` up to the first dot, lower-cased;
* external tools (``hermes profile create``, ``ssh``/``scp``/``rsync``) are fakes first on PATH.

A failure of the requirement raises ``AssertionError("REQ-NNN violated: ...")`` - the signature the
contract gate matches. Anything else (a broken checker, a missing runtime) propagates unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import inspect
import io
import logging
import os
import platform
import socket
import subprocess
import sys
import threading
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import sc_contract_fakes as fakes

HOOK_WAIT = 10.0  # seconds a session-start build may run in a thread of its own


def violated(req: str, reason: str) -> None:
    raise AssertionError("%s violated: %s" % (req, reason))


def require(req: str, condition: Any, reason: str) -> None:
    if not condition:
        violated(req, reason)


@dataclass
class Env:
    root: Path
    home: Path
    bin: Path
    remote: Path
    warnings: list = field(default_factory=list)

    @property
    def hermes(self) -> Path:
        return self.home / ".hermes"

    @property
    def soul(self) -> Path:
        return self.hermes / "soul"

    def profile(self, name: str) -> Path:
        return self.hermes if name == "default" else self.hermes / "profiles" / name

    def soul_md(self, name: str) -> Path:
        return self.profile(name) / "SOUL.md"


class _Collect(logging.Handler):
    def __init__(self, sink: list):
        super().__init__(logging.WARNING)
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self.sink.append(record.getMessage())


def make_env(tmp_path: Path, monkeypatch, host: str = "mac") -> Env:
    """Temporary HOME with ``.hermes`` as the main profile, fake tools first on PATH, this machine = host."""
    env = Env(tmp_path, tmp_path / "home", tmp_path / "bin", tmp_path / "remote")
    for path in (env.home, env.hermes, env.bin, env.remote):
        path.mkdir(mode=0o755, parents=True)
    (env.hermes / "config.yaml").write_text("model: fake\n", encoding="utf-8")
    (env.home / ".gitconfig").write_text(
        "[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    fakes.install(env.bin)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setenv("HERMES_HOME", str(env.hermes))
    monkeypatch.setenv("PATH", os.pathsep.join([str(env.bin), os.environ.get("PATH", "")]))
    monkeypatch.setenv("SC_FAKE_ROOT", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.chdir(env.home)
    set_host(monkeypatch, host)
    _route_hermes(monkeypatch, str(env.bin / "hermes"))
    monkeypatch.setattr(logging.root, "handlers", [*logging.root.handlers, _Collect(env.warnings)])
    monkeypatch.setattr(logging.root, "level", logging.WARNING)
    monkeypatch.setattr(warnings, "showwarning", lambda msg, *a, **k: env.warnings.append(str(msg)))
    return env


def _route_hermes(monkeypatch, fake: str) -> None:
    """A launch of hermes by absolute path or as ``<python> -m hermes_cli.main`` reaches the fake too."""
    real = subprocess.Popen.__init__

    def init(self, args, *a, **k):
        if isinstance(args, (list, tuple)) and args:
            argv = [os.fsdecode(x) for x in args]
            if os.path.basename(argv[0]) == "hermes":
                args = [fake, *argv[1:]]
            elif argv[1:3] == ["-m", "hermes_cli.main"]:
                args = [fake, *argv[3:]]
        real(self, args, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)


def set_host(monkeypatch, host: str) -> None:
    """This machine is ``host`` for every stdlib probe of the host name."""
    node = "%s.local" % host
    real = os.uname()
    monkeypatch.setattr(socket, "gethostname", lambda: node)
    monkeypatch.setattr(platform, "node", lambda: node)
    monkeypatch.setattr(platform, "_uname_cache", None, raising=False)
    monkeypatch.setattr(os, "uname", lambda: os.uname_result(
        (real.sysname, node, real.release, real.version, real.machine)))


# ── the registration surface ────────────────────────────────────────────────


class RecordingContext:
    """The PluginContext subset a plugin registers through, recorded instead of installed."""

    def __init__(self, profile_name: str):
        self.plugin_id = "soul-composer"
        self.profile_name = profile_name
        self.hooks: dict[str, list] = {}
        self.cli: dict[str, SimpleNamespace] = {}

    def get_config(self, key: str, default: Any = None) -> Any:
        return default

    def has_plugin(self, plugin_id: str) -> bool:
        """Loaded and enabled, as ``hermes_cli/plugins_context.py:59-65``: here, its module is imported."""
        return "hermes_plugins.%s" % plugin_id.replace("-", "_") in sys.modules

    def register_hook(self, hook_name: str, callback: Callable, **_: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn=None, **_: Any):
        self.cli[name] = SimpleNamespace(help=help, setup_fn=setup_fn, handler_fn=handler_fn)

    def __getattr__(self, name: str) -> Callable:
        if name.startswith(("register_", "on_")):
            return lambda *a, **k: None
        raise AttributeError(name)


@dataclass
class Result:
    rc: int
    text: str

    def lines(self, *needles: str) -> list[str]:
        """Output lines naming every needle (case-insensitive)."""
        return [ln for ln in self.text.splitlines() if all(n.lower() in ln.lower() for n in needles)]


@dataclass
class Surface:
    ctx: RecordingContext
    env: Env
    req: str

    def run(self, *argv: str) -> Result:
        """``hermes soul <argv>``: the plugin's own argparse tree and handler, output collected."""
        cmd = self.ctx.cli.get("soul")
        require(self.req, cmd is not None, "no `hermes soul` CLI command is registered")
        parser = argparse.ArgumentParser(prog="hermes soul")
        cmd.setup_fn(parser)
        if cmd.handler_fn is not None:
            parser.set_defaults(func=cmd.handler_fn)
        out, start = io.StringIO(), len(self.env.warnings)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                args = parser.parse_args(list(argv))
                require(self.req, callable(getattr(args, "func", None)), "`hermes soul` has no handler")
                rc = args.func(args)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        text = out.getvalue() + "\n" + "\n".join(self.env.warnings[start:])
        return Result(rc if isinstance(rc, int) else 0, text)

    def session_start(self) -> Result:
        """Fires ``on_session_start`` like Hermes does and waits for threads it started."""
        before, start = set(threading.enumerate()), len(self.env.warnings)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            for cb in self.ctx.hooks.get("on_session_start", []):
                result = cb(**_accepted(cb, {"session_id": "sc-contract", "model": "fake", "platform": "cli"}))
                if inspect.iscoroutine(result):
                    asyncio.run(result)
            for thread in set(threading.enumerate()) - before:
                thread.join(HOOK_WAIT)
        return Result(0, out.getvalue() + "\n" + "\n".join(self.env.warnings[start:]))


def _accepted(callback: Callable, payload: dict) -> dict:
    """The kwargs Hermes passes a hook: all for ``**kw``, else only declared names (plugins_dispatch.py:249-263)."""
    try:
        params = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        return dict(payload)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(payload)
    kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return {k: v for k, v in payload.items() if k in params and params[k].kind in kinds}


def _purge() -> None:
    for name in [m for m in sys.modules if m == "soulcomposer" or m.startswith("soulcomposer.")]:
        del sys.modules[name]


def product_loader(env: Env, req: str) -> Callable[..., Surface]:
    """``load(profile="default")``: a fresh import of the real plugin, registered in that profile."""

    def load(profile_name: str = "default") -> Surface:
        os.environ["HERMES_HOME"] = str(env.profile(profile_name))
        if sys.modules.get("soulcomposer", False) is not None:
            _purge()
        try:
            plugin = importlib.import_module("soulcomposer")
        except ImportError as exc:
            if (getattr(exc, "name", "") or "").split(".")[0] == "soulcomposer":
                violated(req, "the soul-composer plugin is not loadable (%r)" % exc)
            raise
        # The repo root on sys.path makes soulcomposer/ with only SPIKE.md a bare namespace package.
        require(req, getattr(plugin, "__file__", None),
                "the soul-composer plugin is not loadable (no soulcomposer/__init__.py)")
        require(req, callable(getattr(plugin, "register", None)), "soulcomposer has no register(ctx)")
        ctx = RecordingContext(profile_name)
        plugin.register(ctx)
        return Surface(ctx, env, req)

    return load


def run_checker(check: Callable, req: str, tmp_path: Path, monkeypatch) -> None:
    """What a check_*.py test does: a fresh environment, the real plugin, one requirement."""
    env = make_env(tmp_path, monkeypatch)
    try:
        check(product_loader(env, req), env, monkeypatch)
    finally:
        _purge()
