"""Fixture boards built with the stock ``hermes_cli.kanban_db`` API on the temporary HERMES_HOME, the
question-line reader, the tick-lock holder and the fakes of the owner contract and the harness runner."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

STALE = 2 * 3600 + 300  # past the claim TTL plus the stock stale_running grace (1 h)
QID = re.compile(r"/kanban-ask\s+([^\s,;:)\]]+)")
HB = re.compile(r"^\[heartbeat\] \S+ — .+; next: .+", re.S)


def kb():
    import hermes_cli.kanban_db as kanban_db

    return kanban_db


class Board:
    """One stock board; every fixture is stamped with the frozen clock of ``env``."""

    def __init__(self, env, slug: str | None = None):
        from hermes_cli.kanban_db_connect import connect

        if slug:
            from hermes_cli.kanban_db_boards import create_board

            create_board(slug)
        self.env, self.slug = env, slug
        self.conn = connect(board=slug) if slug else connect()

    def task(self, task_id: str):
        task = kb().get_task(self.conn, task_id)
        assert task is not None, f"fixture card {task_id} not found"
        return task

    def create(self, title: str, assignee: str | None = "coder", body: str | None = None) -> str:
        return kb().create_task(self.conn, title=title, assignee=assignee, body=body)

    def claimed(self, title: str, assignee: str = "coder", ttl: int = 6 * 3600) -> str:
        task_id = self.create(title, assignee)
        assert kb().claim_task(self.conn, task_id, ttl_seconds=ttl) is not None, "fixture claim failed"
        return task_id

    def dead(self, title: str, assignee: str = "coder") -> str:
        """A running task whose claim lapses in a minute and that has no live worker: after ``STALE``
        seconds it is the stock ``stale_running`` finding (a dead executor)."""
        return self.claimed(title, assignee, ttl=60)

    def reclaim_by_dispatcher(self, task_id: str) -> None:
        """The stock dispatcher picks the returned task up again (a new executor that dies too)."""
        assert kb().claim_task(self.conn, task_id, ttl_seconds=60) is not None, "fixture re-claim failed"

    def review(self, title: str, assignee: str = "coder") -> str:
        task_id = self.create(title, assignee)
        assert kb().request_review(self.conn, task_id, summary="ready for review", force=True), "fixture review failed"
        return task_id

    def cycling(self, title: str, assignee: str = "coder") -> str:
        """A run that keeps looping: four block/unblock cycles a minute apart (stock
        ``block_unblock_cycling``), then claimed again; kinds alternate so the stock breaker stays out."""
        task_id = self.create(title, assignee)
        for n, kind in enumerate((None, "transient", None, "transient")):
            kb().block_task(self.conn, task_id, reason="loop %d" % n, kind=kind)
            self.env.clock.advance(60)
            kb().unblock_task(self.conn, task_id)
            self.env.clock.advance(60)
        assert kb().claim_task(self.conn, task_id, ttl_seconds=6 * 3600) is not None, "fixture claim failed"
        return task_id

    def needs_input(self, title: str, reason: str, assignee: str = "coder") -> str:
        """A task an owner (or the compaction-quality watchdog) blocked with needs_input."""
        task_id = self.create(title, assignee)
        assert kb().block_task(self.conn, task_id, reason=reason, kind="needs_input"), "fixture block failed"
        return task_id

    def human_comment(self, task_id: str, text: str) -> None:
        kb().add_comment(self.conn, task_id, "human", text)

    def comments(self, task_id: str) -> list[str]:
        return [c.body for c in kb().list_comments(self.conn, task_id)]

    def hb_comments(self, task_id: str) -> list[str]:
        return [b for b in self.comments(task_id) if b.startswith("[heartbeat]")]

    def events(self, task_id: str) -> list[str]:
        return [e.kind for e in kb().list_events(self.conn, task_id)]

    def asked(self, task_id: str) -> bool:
        """Blocked with needs_input: the stock form of a human question."""
        task = self.task(task_id)
        return task.status == "blocked" and task.block_kind == "needs_input"

    def snapshot(self, task_id: str) -> tuple:
        task = self.task(task_id)
        return task.status, task.assignee, task.claim_lock, task.block_kind


def question_lines(out: str, board: Board, task_id: str) -> list[str]:
    task = board.task(task_id)
    return [line for line in out.splitlines()
            if "/kanban-ask " in line and (task_id in line or task.title in line)]


def qid_of(out: str, board: Board, task_id: str) -> str | None:
    for line in question_lines(out, board, task_id):
        found = QID.search(line)
        if found:
            return found.group(1)
    return None


class LockHolder:
    """Another tick holding ``tick.lock``: a child process takes both the flock and the POSIX lock."""

    # macOS ties flock and POSIX locks together (the second attempt then fails, not blocks); Linux keeps both
    # it lets go after 20 s at the latest, so a tick that blocks on the lock acts late instead of hanging
    SCRIPT = ("import fcntl, select, sys\nf = open(sys.argv[1], 'a+')\nfcntl.flock(f, fcntl.LOCK_EX)\n"
              "try:\n    fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\nexcept OSError:\n    pass\n"
              "print('locked', flush=True)\nselect.select([sys.stdin], [], [], 20)\n")

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen([sys.executable, "-I", "-c", self.SCRIPT, str(path)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert self.proc.stdout is not None
        assert self.proc.stdout.readline().strip() == "locked", "lock holder did not start"

    def release(self) -> None:
        self.proc.communicate("", timeout=10)


class OwnerFake:
    """An owner contract: records every operation; ``answer`` is its return value, an exception, or a
    ``threading.Event`` the call hangs on (up to 15 s)."""

    def __init__(self, answer: Any = True):
        self.answer, self.calls = answer, []

    def _op(self, name: str, *args: Any) -> bool:
        self.calls.append((name, *args))
        if isinstance(self.answer, BaseException):
            raise self.answer
        if isinstance(self.answer, threading.Event):
            self.answer.wait(15)
            return True
        return self.answer

    def nudge(self, task_id: str, text: str) -> bool:
        return self._op("nudge", task_id, text)

    def continue_(self, task_id: str) -> bool:
        return self._op("continue", task_id)

    def stop(self, task_id: str, reason: str) -> bool:
        return self._op("stop", task_id, reason)

    def escalate(self, task_id: str, signal: str, detail: str) -> bool:
        return self._op("escalate", task_id, signal, detail)

    def ops(self, task_id: str) -> list[str]:
        return [c[0] for c in self.calls if c[1] == task_id]


def _structured(schema: Any, items: list) -> dict | None:
    """The answer in the shape the step's output schema asks for: the object's array property; no schema,
    no structured answer (as with a real harness)."""
    if not isinstance(schema, dict):
        return None
    props = schema.get("properties") or {}
    key = next((k for k, v in props.items() if isinstance(v, dict) and v.get("type") == "array"), "items")
    return {key: items}


class SupervisorFake:
    """Replaces ``harnessrunner.Runner`` (every import path) by a recorder; ``answer(step) -> items``."""

    def __init__(self, monkeypatch, answer: Callable[[Any], list] = lambda step: []):
        import harnessrunner
        import harnessrunner.api as api
        from harnessrunner import schema

        self.steps, self.sent = [], []
        fake = self

        class FakeRunner:
            def __init__(self, *args: Any, **kwargs: Any):
                pass

            def run_step(self, step):
                fake.steps.append(step)
                raw = _structured(step.output_schema, answer(step))  # validated as the real Runner does
                structured, errors = schema.validate(step.output_schema, raw, json.dumps(raw)) if raw is not None else (None, ())
                return api.StepResult(json.dumps(raw), Path(step.step_file), "s-1", step.harness,
                                      step.model or "m", step.effort, "subscription", structured, errors, 0, None, 0)

            def send(self, task_id, text, mode):
                fake.sent.append((task_id, text, mode))

            def stop(self, task_id):
                fake.sent.append((task_id, None, "stop"))

            def resume(self, task_id):
                fake.sent.append((task_id, None, "resume"))
                return self.run_step(fake.steps[-1]) if fake.steps else None

        monkeypatch.setattr(harnessrunner, "Runner", FakeRunner, raising=False)
        monkeypatch.setattr(api, "Runner", FakeRunner, raising=False)
        try:
            import harnessrunner.runner as runner_mod
        except Exception:  # the runner facade pulls Hermes modules; a broken one only loses this path
            runner_mod = None
        if runner_mod is not None:
            monkeypatch.setattr(runner_mod, "Runner", FakeRunner)


def start(load, monkeypatch, settings: dict | None = None, answer: Callable[[Any], list] = lambda step: []):
    """Load the plugin with a harness runner that never runs a real harness; the fake, installed before
    the import, is ``surface.supervisor`` (None without harness-runner)."""
    try:
        fake = SupervisorFake(monkeypatch, answer)
    except ImportError:  # no harness-runner: nothing real can run either
        fake = None
    surface = load(settings)
    surface.supervisor = fake
    return surface
