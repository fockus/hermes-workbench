"""The world of the kanban-heartbeat integration tests: the real plugin registered into a recording context,
the committed ``tick.main`` entry with its real ports, ``/kanban-ask`` through the registered command, and the
external boundaries only (the frozen clock of ``hb_env``, a dead worker pid, the journal reader).

Named kh_int_world: tests/ helper folders share one sys.path, so a shared basename collides."""

from __future__ import annotations

import contextlib
import io
import sqlite3
import subprocess
import sys
from typing import Any, Callable

QUESTION = "/kanban-ask "


class Ctx:
    """The PluginContext subset heartbeat uses, recorded instead of installed."""

    def __init__(self, settings: dict | None = None):
        self.settings = dict(settings or {})
        self.commands: dict[str, Callable] = {}
        self.cli: dict[str, Any] = {}
        self.answers: list = []
        self.asked: list = []

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def redact_text(self, text: str, *, force: bool = False) -> str:
        from agent.redact import redact_sensitive_text

        return redact_sensitive_text(text, force=True)

    def ask_choice(self, question: str, choices: list) -> str | None:
        self.asked.append((question, list(choices)))
        return self.answers.pop(0) if self.answers else None

    def register_command(self, name: str, handler: Callable, **_: Any) -> None:
        self.commands[name] = handler

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn: Callable, **_: Any) -> None:
        self.cli[name] = handler_fn


class World:
    def __init__(self, env, settings: dict | None = None):
        import heartbeat

        self.env, self.ctx = env, Ctx(settings)
        self.asked = self.ctx.asked
        heartbeat.register(self.ctx)

    def tick(self) -> list[str]:
        """One cron firing through the committed entry; the printed lines."""
        from heartbeat import tick

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tick.main(self.ctx)
        return out.getvalue().splitlines()

    def ask(self, raw: str, *answers: str) -> str:
        """``/kanban-ask <raw>`` through the registered command; ``answers`` feed ``ask_choice``."""
        self.ctx.answers[:] = list(answers)
        return self.ctx.commands["kanban-ask"](raw)

    def journal(self, task_id: str | None = None) -> list[tuple]:
        return journal(self.env, task_id)


def journal(env, task_id: str | None = None) -> list[tuple]:
    """``(task_id, action, reason, source)`` rows of the heartbeat journal, oldest first."""
    path = env.state / "heartbeat.db"
    if not path.is_file():
        return []
    with contextlib.closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT task_id, action, reason, source FROM journal ORDER BY id").fetchall()
    return [r for r in rows if task_id is None or r[0] == task_id]


def questions(lines: list[str], task_id: str) -> list[str]:
    return [x for x in lines if QUESTION in x and task_id in x]


def qid(lines: list[str], task_id: str) -> str:
    (found,) = questions(lines, task_id)
    return found.rsplit(QUESTION, 1)[1].split()[0]


def dead_pid() -> int:
    """The pid of a worker process that has exited and been reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def worker_gone(board, task_id: str) -> None:
    """The claimed task's worker process is gone: its recorded pid is a dead one."""
    pid = dead_pid()
    with board.conn:
        board.conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, task_id))
        board.conn.execute("UPDATE task_runs SET worker_pid = ? WHERE task_id = ?", (pid, task_id))
