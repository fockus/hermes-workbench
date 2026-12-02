"""Shared harness of the hermes-recall contract checkers (spec Task 1).

A checker drives the product only through what design.md names: the service HTTP API of design
§ Contract, the store files and tables under ``$HERMES_HOME/recall/`` (tasks.md Task 2), the plugin's
registrations with Hermes (``recall_search`` tool, prompt section, hooks) and
``python -m hermes_recall.eval``. Conventions every implementation must meet, beyond the spec text:

* the service package is ``recall/hermes_recall`` (importable with ``recall/`` on sys.path) and
  ``hermes_recall.server.create_server(home, *, port=0, embedder=None, reranker=None)`` returns a
  ``socketserver.BaseServer`` bound to 127.0.0.1 whose ``serve_forever`` the caller runs; ``home``
  is the Hermes root (profile ``default`` there, profile ``X`` in ``home/profiles/X``); ``embedder``
  is a design ``Embedder``; ``reranker(query, fragments) -> scores`` is the REQ-012 option (None: off);
  status ``loaded`` is true from the first embed call until ``embedder.unload()``;
* time is read through ``time.time()`` / ``time.monotonic()``; a background idle check runs at
  least every 5 s real time (the 15-minute unload needs no request); the 5-minute reconciliation age
  is judged at least on every request;
* sources (as the memory-bank plugin's ``resolve_bank``): the general bank
  ``<profile home>/.memory-bank``; a Hermes project (``projects.db``) has its bank in
  ``<folder>/.memory-bank`` when the folder has one, else in ``<profile home>/projects/<slug>/.memory-bank``,
  and its wiki in ``<profile home>/projects/<slug>/llm-wiki``; the shared wiki is ``home/llm-wiki``
  (``wiki/`` pages and ``raw/`` Markdown or text); sessions are ``<profile home>/state.db`` (stock
  schema; tool messages are not indexed); a hit's ``scope`` is ``project:<slug>``, ``general`` or
  ``wiki:shared``;
* ``hermes_recall.embedders.load(name)`` for ``frida``, ``pplx-v1``, ``pplx-context`` opens
  ``$HERMES_HOME/recall/models/<name>/{model.onnx,tokenizer.json}`` with ``onnxruntime`` and
  ``tokenizers`` (the checkers install a fake ONNX session); the eval questions file holds one
  ``{"question", "source"}`` object per line;
* the plugin is the package ``recall.plugin`` (``register(ctx)``); it reads ``service_url`` and
  ``wiki_runtime_root`` (the llm-wiki runtime: ``.venv/bin/python scripts/wiki.py <cmd> --root R``)
  from ``ctx.get_config``, the session scope from ``ctx.session_cwd()``, summaries via
  ``ctx.llm.complete``; references are injected as ``pre_llm_call`` context or ``ctx.inject_message``.

A failure of the requirement raises ``AssertionError("REQ-NNN violated: ...")`` - the signature the
contract gate matches. Anything else (a broken checker, a missing runtime) propagates unchanged.
"""

from __future__ import annotations

import importlib
import io
import json
import logging
import runpy
import socket
import sys
import time
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[3]


def violated(req: str, reason: str) -> None:
    raise AssertionError("%s violated: %s" % (req, reason))


def require(req: str, condition: Any, reason: str) -> None:
    if not condition:
        violated(req, reason)


def eventually(fn: Callable[[], Any], timeout: float = 8.0, step: float = 0.05) -> Any:
    """The first truthy ``fn()`` within ``timeout`` real seconds, else the last value."""
    deadline = time.perf_counter() + timeout
    value = fn()
    while not value and time.perf_counter() < deadline:
        time.sleep(step)
        value = fn()
    return value


@dataclass
class Env:
    root: Path
    home: Path
    hermes_home: Path
    work: Path
    warnings: list = field(default_factory=list)
    clock: "Clock | None" = None
    ports: set = field(default_factory=set)


class Clock:
    """Shifts ``time.time`` and ``time.monotonic`` forward by ``advance`` (real time still flows)."""

    def __init__(self, monkeypatch):
        self.offset = 0.0
        real_time, real_mono = time.time, time.monotonic
        monkeypatch.setattr(time, "time", lambda: real_time() + self.offset)
        monkeypatch.setattr(time, "monotonic", lambda: real_mono() + self.offset)

    def advance(self, seconds: float) -> None:
        self.offset += seconds


class _Collect(logging.Handler):
    def __init__(self, sink: list):
        super().__init__(logging.INFO)
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        self.sink.append(record.getMessage())


def _loopback_only(monkeypatch, ports: set) -> None:
    """No network and no model call leaves the machine: only loopback connections to the ports the
    checker started (``ports``) are allowed, so a user's own recall service is never reached."""
    def guard(sock, address) -> None:
        if sock.family != socket.AF_UNIX:
            host = address[0] if isinstance(address, tuple) else address
            if isinstance(host, str) and host not in ("127.0.0.1", "localhost", "::1"):
                raise OSError("contract checker: network access to %r refused" % (host,))
            if isinstance(address, tuple) and address[1] not in ports:
                raise OSError("contract checker: loopback port %r is not one the checker started" % (address[1],))

    # Hermes's bootstrap replaces socket.create_connection with a racer that calls connect_ex.
    for method in ("connect", "connect_ex"):
        real = getattr(socket.socket, method)
        monkeypatch.setattr(socket.socket, method,
                            lambda sock, address, _real=real: (guard(sock, address), _real(sock, address))[1])
    try:
        from agent import auxiliary_client
    except ImportError:
        return

    def refuse(*_a, **_k):
        raise RuntimeError("contract checker: auxiliary model calls go through ctx.llm")

    for name in ("call_llm", "async_call_llm"):
        if hasattr(auxiliary_client, name):
            monkeypatch.setattr(auxiliary_client, name, refuse)


def make_env(tmp_path: Path, monkeypatch) -> Env:
    """Temporary HOME, HERMES_HOME and work folder (cwd); loopback-only network; a shiftable clock."""
    env = Env(tmp_path, tmp_path / "home", tmp_path / "hermes", tmp_path / "work")
    for path in (env.home, env.hermes_home, env.work):
        path.mkdir(mode=0o755)
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setenv("HERMES_HOME", str(env.hermes_home))
    monkeypatch.chdir(env.work)
    monkeypatch.setattr(logging.root, "handlers", [*logging.root.handlers, _Collect(env.warnings)])
    monkeypatch.setattr(logging.root, "level", logging.INFO)
    _loopback_only(monkeypatch, env.ports)
    env.clock = Clock(monkeypatch)
    return env


def http(method: str, url: str, body: Any = None, timeout: float = 5.0) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, raw.decode(errors="replace")


class Product:
    """The product surfaces a checker uses; a missing one is the declared red of ``req``."""

    def __init__(self, env: Env, req: str, monkeypatch):
        self.env, self.req, self.monkeypatch = env, req, monkeypatch

    def _module(self, name: str, what: str | None = None):
        self.monkeypatch.syspath_prepend(str(REPO / "recall"))
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name and (name + ".").startswith(exc.name + "."):
                violated(self.req, "%s (%r)" % (what or "%s is not importable" % name, exc))
            raise

    def _function(self, module: str, name: str):
        fn = getattr(self._module(module), name, None)
        require(self.req, callable(fn), "%s.%s is missing" % (module, name))
        return fn

    def create_server(self, home: Path, *, embedder: Any, reranker: Any = None):
        create = self._function("hermes_recall.server", "create_server")
        return create(home, port=0, embedder=embedder, reranker=reranker)

    def plugin(self):
        for mod in [m for m in sys.modules if m == "recall.plugin" or m.startswith("recall.plugin.")]:
            del sys.modules[mod]
        plugin = self._module("recall.plugin", "the recall plugin is not loadable")
        require(self.req, getattr(plugin, "__file__", None),
                "the recall plugin is not loadable (no recall/plugin/__init__.py)")
        require(self.req, callable(getattr(plugin, "register", None)), "recall.plugin has no register(ctx)")
        return plugin

    def load_embedder(self, name: str):
        return self._function("hermes_recall.embedders", "load")(name)

    def run_eval(self, argv: list[str]) -> str:
        """``python -m hermes_recall.eval <argv>`` in-process; its stdout."""
        self._module("hermes_recall.eval", "python -m hermes_recall.eval is not runnable")
        out = io.StringIO()
        self.monkeypatch.setattr(sys, "argv", ["hermes_recall.eval", *argv])
        try:
            with redirect_stdout(out):
                runpy.run_module("hermes_recall.eval", run_name="__main__", alter_sys=False)
        except SystemExit as exc:
            require(self.req, exc.code in (0, None), "python -m hermes_recall.eval exited %r" % (exc.code,))
        return out.getvalue()


def product_loader(env: Env, req: str, monkeypatch) -> Product:
    return Product(env, req, monkeypatch)


def run_checker(check: Callable, req: str, tmp_path: Path, monkeypatch) -> None:
    """What a check_*.py test does: a fresh environment, the real product, one requirement."""
    env = make_env(tmp_path, monkeypatch)
    check(product_loader(env, req, monkeypatch), env, monkeypatch)
