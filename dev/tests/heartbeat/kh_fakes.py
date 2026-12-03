"""Helpers of the kanban-heartbeat unit tests: recording tick ports, the model-client watch, and the tick,
finding, journal and ask-port helpers of the executor tests.

Named kh_fakes (not fakes): tests/ helper folders share one sys.path, so a shared basename collides.
"""

from __future__ import annotations

import contextlib
import sqlite3
import sys

from kh_contract_harness import RecordingContext, model_modules


class RecordingPorts:
    """detect -> route -> act -> deliver that record their calls; ``lines`` is what deliver returns."""

    def __init__(self, findings_per_board: dict | None = None, lines: list[str] | None = None):
        self.findings_per_board = findings_per_board or {}
        self.lines = list(lines or [])
        self.calls: list[tuple] = []

    def detect(self, conn, board: str, tick) -> list:
        self.calls.append(("detect", board))
        return list(self.findings_per_board.get(board, []))

    def route(self, findings: list, tick) -> list:
        self.calls.append(("route", tuple(findings)))
        return [("decision", f) for f in findings]

    def act(self, conn, decisions: list, tick) -> None:
        self.calls.append(("act", tuple(decisions)))

    def deliver(self, tick) -> list[str]:
        self.calls.append(("deliver",))
        return self.lines

    def ports(self):
        from heartbeat.tick import Ports

        return Ports(detect=self.detect, route=self.route, act=self.act, deliver=self.deliver)


def forget_model_clients(monkeypatch) -> None:
    """Unload every model client for this test, so an import by the tick shows up in ``model_modules()``."""
    for name in model_modules():
        monkeypatch.delitem(sys.modules, name)
        parent, _, child = name.rpartition(".")
        if sys.modules.get(parent) is not None:
            monkeypatch.delattr(sys.modules[parent], child, raising=False)


def _tick(env, settings=None, disabled=frozenset()):
    from heartbeat.store import Store
    from heartbeat.tick import Tick

    return Tick(RecordingContext(settings), Store(env.state / "heartbeat.db"), env.clock.now, frozenset(disabled))


def _finding(env, board, task_id, kind, settings=None):
    from heartbeat import detect

    found = [f for f in detect.scan(board.conn, "default", _tick(env, settings)) if f.task_id == task_id]
    return next(f for f in found if f.kind == kind)


def _journal(env):
    path = env.state / "heartbeat.db"
    if not path.is_file():
        return []
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT task_id, action, reason, source FROM journal ORDER BY id").fetchall()


def _run_tick(env, settings=None, executor=None):
    from heartbeat import tick

    ports = tick.Ports() if executor is None else tick.Ports(act=executor.act)
    return tick.run(RecordingContext(settings), ports)


class Asked:
    """The ask port: records ``(task_id, question)``."""

    def __init__(self):
        self.calls = []

    def __call__(self, conn, task, question, tick):
        self.calls.append((task.id, question))
