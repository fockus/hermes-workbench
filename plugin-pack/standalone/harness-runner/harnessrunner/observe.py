"""Progress, kanban and the cost ledger (REQ-028, NFR-002, NFR-003).

`Progress` is the Runner's built-in observer. Each stream event becomes a console line (the
`harnessrunner` logger) and a line in the step's stream log `runs/<task>/stream.log` (0600; what
`harness_read` tails). A step whose task id is a task on the kanban board also gets heartbeats on its
claim (at most one per HEARTBEAT_EVERY seconds) and a comment per turn reply or usage limit. Every text,
and every string field of a ledger line, is masked by Hermes' own redactor first; harness stderr is
never stored (`process.Run`). `finish` writes the step's one line to
`$HERMES_HOME/harness/ledger.jsonl` (0600): harness, model, effort, auth method, tokens, duration and
fallback.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from agent.redact import redact_sensitive_text
from hermes_cli import kanban_db
from hermes_cli.kanban_db_connect import connect_closing
from hermes_constants import get_hermes_home

from .adapters import Event
from .api import StepResult, StepSpec
from .store import harness_dir, task_key

logger = logging.getLogger(__name__)
HEARTBEAT_EVERY = 30.0  # seconds between claim heartbeats of one step
LINE_LIMIT, COMMENT_LIMIT = 300, 2000  # characters of a console line and of a kanban comment
STREAM_ROTATE = 4 * 1024 * 1024  # a stream log past this size is moved to stream.log.1 at the next start
AUTHOR = "harness-runner"


def mask(text: str) -> str:
    return redact_sensitive_text(text, force=True)


def stream_path(task_id: str) -> Path:
    return harness_dir("runs") / task_key(task_id) / "stream.log"


def _append(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as fh:
        fh.write(text)


def _line(event: Event) -> str | None:
    if event.kind == "session":
        return "session %s%s" % (event.session_id, " (%s)" % event.model if event.model else "")
    if event.kind == "limit":
        return "usage limit" + (", resets at %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(event.resets_at))
                                if event.resets_at else "")
    if event.kind == "result":
        return ("error: " if event.is_error else "reply: ") + event.text
    return event.text or None


class Progress:
    """Observer of every step of one Runner: console, stream log, kanban."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._boards: dict[str, bool] = {}  # task -> it is a task on the kanban board
        self._beats: dict[str, float] = {}  # task -> time of its last heartbeat

    def start(self, step: StepSpec, *, board_writes: bool = True) -> None:
        path = stream_path(step.task_id)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.exists() and path.stat().st_size > STREAM_ROTATE:
            os.replace(path, path.with_name("stream.log.1"))
        self._boards[step.task_id] = board_writes and _on_board(step.task_id)
        self._beats.pop(step.task_id, None)
        self._say(step.task_id, "start %s role=%s model=%s effort=%s" % (step.harness, step.role, step.model,
                                                                          step.effort))

    def __call__(self, task: str, event: Event) -> None:
        line = _line(event)
        line = mask(line) if line else None  # masked once here: kanban gets the same text as the console
        if line:
            self._say(task, line)
        if not self._boards.get(task):
            return
        now = self.clock()
        beat = self._beats.get(task)
        with connect_closing() as conn:
            if beat is None or now - beat >= HEARTBEAT_EVERY:
                self._beats[task] = now
                kanban_db.heartbeat_claim(conn, task)
            if line and event.kind in ("result", "limit"):
                kanban_db.add_comment(conn, task, AUTHOR, line[:COMMENT_LIMIT])

    def finish(self, step: StepSpec, result: StepResult, duration: float) -> None:
        record = {"ts": round(time.time(), 3), "task_id": step.task_id, "role": step.role, "lane": step.lane,
                  "harness": result.harness, "model": result.model, "effort": result.effort,
                  "auth_method": result.auth_method, "tokens": result.tokens, "duration_s": round(duration, 3),
                  "fallback": result.fallback_used, "exit_status": result.exit_status}
        record = {key: mask(value) if isinstance(value, str) else value for key, value in record.items()}
        try:
            home = get_hermes_home() / "harness"
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
            _append(home / "ledger.jsonl", json.dumps(record) + "\n")
        except OSError:
            logger.exception("harness %s: the cost ledger line was not written", step.task_id)
        self._say(step.task_id, "finished %s exit %s in %.1f s" % (result.harness, result.exit_status, duration))
        self._boards.pop(step.task_id, None)
        self._beats.pop(step.task_id, None)

    @staticmethod
    def _say(task: str, text: str) -> None:
        text = mask(text)  # also the step's own metadata (model, role, ...): any field may carry a token
        logger.info("harness %s: %s", mask(task), text[:LINE_LIMIT])
        _append(stream_path(task), text + "\n")


def _on_board(task_id: str) -> bool:
    """True when `task_id` is a task on the kanban board; a missing board is never created."""
    try:
        if not kanban_db.kanban_db_path().exists():
            return False
        with connect_closing() as conn:
            return kanban_db.get_task(conn, task_id) is not None
    except Exception:  # a broken or fenced board must not stop a step
        logger.warning("harness %s: kanban board unavailable, no heartbeats or comments", task_id, exc_info=True)
        return False
