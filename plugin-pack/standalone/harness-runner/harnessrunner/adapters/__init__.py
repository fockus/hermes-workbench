"""Harness adapters: how one harness CLI is started, resumed, steered and read.

An adapter turns a resolved `Plan` into a `Launch` (argv, the first stdin message, a session id
pinned before the start, and a parser for this run's stream). The process manager owns the
process; the adapter owns the CLI dialect.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

MODULES = {"claude-code": ".claude", "codex": ".codex", "pi": ".pi"}  # relative: Hermes loads the plugin under its own name


@dataclass(frozen=True)
class Plan:
    """One run of a step with its profile values resolved."""

    binary: str
    prompt: str
    model: str | None  # model id
    effort: str | None  # the harness's own effort value
    session_id: str | None  # the session to resume; None starts a new one
    workdir: Path  # private per-step directory for files the CLI reads or writes
    cwd: Path | None = None  # the step's working tree
    prompt_file: Path | None = None  # system prompt to append
    read_only: bool = False
    network: bool = True
    args: tuple[str, ...] = ()  # extra flags from process hooks


@dataclass(frozen=True)
class Event:
    kind: str  # session | progress | limit | result | uc (raw["relay"]: lines a sandboxed `uc` printed)
    session_id: str | None = None
    text: str = ""
    model: str | None = None
    tokens: int | None = None
    is_error: bool = False
    structured: dict | None = None
    resets_at: float | None = None  # limit: when the harness says the limit resets (epoch seconds)
    raw: dict | None = None


@dataclass(frozen=True)
class Launch:
    argv: list[str]
    stdin: str | None  # first message of a live harness; None closes stdin at the start
    session_id: str | None  # pinned before the start; otherwise learnt from the stream
    parse: Callable[[str], Event | None]  # one stdout line -> event; stateful per run
    abort: str | None = None  # stdin line a stop sends first, so the harness settles (Pi rpc `abort`)
    groups: Path | None = None  # file of pgids the harness's own detached shells recorded; killed at the end


class Adapter(Protocol):
    harness: str
    live: bool  # send() writes to the running process's stdin

    def launch(self, plan: Plan) -> Launch: ...

    def message(self, text: str) -> str: ...


def get_adapter(harness: str) -> Adapter:
    if harness not in MODULES:
        raise ValueError("no adapter for harness %r" % harness)
    return importlib.import_module(MODULES[harness], __package__).ADAPTER
