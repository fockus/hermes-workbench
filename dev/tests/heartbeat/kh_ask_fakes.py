"""Helpers of the KH-ASK tests: the question-line reader for the ``/kanban-ask`` command name and the store
reader. The frozen contract board reads ``/heartbeat <qid>``, which stock Hermes keeps as a built-in name."""

from __future__ import annotations

import contextlib
import re
import sqlite3

QID = re.compile(r"/kanban-ask\s+([a-z0-9]+)")


def question_lines(out: str, board, task_id: str) -> list[str]:
    task = board.task(task_id)
    return [line for line in out.splitlines()
            if "/kanban-ask " in line and (task_id in line or task.title in line)]


def qid_of(out: str, board, task_id: str) -> str | None:
    for line in question_lines(out, board, task_id):
        found = QID.search(line)
        if found:
            return found.group(1)
    return None


def rows(env) -> list[tuple]:
    """``(qid, board, task_id, text, action, open, delivered, reminded)`` in creation order."""
    path = env.state / "heartbeat.db"
    if not path.is_file():
        return []
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT qid, board, task_id, text, action, open, delivered, reminded FROM questions"
                            " ORDER BY created, rowid").fetchall()


def journal(env, task_id: str) -> list[tuple]:
    """``(action, reason)`` journal rows of one task."""
    with contextlib.closing(sqlite3.connect(env.state / "heartbeat.db")) as conn:
        return conn.execute("SELECT action, reason FROM journal WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()


TOKEN = "tok-HB-0123456789"


class Ctx:
    """The PluginContext subset ``/kanban-ask`` uses: ``ask_choice`` answers from a script and records the
    question; ``redact_text`` masks ``TOKEN``."""

    def __init__(self, settings=None, answers=()):
        self.settings, self.answers, self.asked, self.commands = dict(settings or {}), list(answers), [], {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_cli_command(self, *args, **kwargs):
        return None

    def register_command(self, name, handler, description="", **kwargs):
        self.commands[name] = handler

    def ask_choice(self, question, choices):
        self.asked.append((question, list(choices)))
        return self.answers.pop(0) if self.answers else None

    def redact_text(self, text, *, force=False):
        return text.replace(TOKEN, "***")


def command(raw, *answers, settings=None):
    """``/kanban-ask <raw>`` through ``register(ctx)``; returns ``(reply, ctx)``."""
    import heartbeat

    ctx = Ctx(settings, answers)
    heartbeat.register(ctx)
    return ctx.commands["kanban-ask"](raw) or "", ctx
