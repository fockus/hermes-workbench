"""One-use, in-process Kanban launch authority. No serialized step can recreate a grant."""

# pyright: reportMissingImports=false

from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
import weakref
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_dispatch import (
    UNVERIFIED_WORKER_FINGERPRINT,
    _process_fingerprint,
)

from .api import StepSpec

MANUAL_ASSIGNEE = "harness:manual"
_ISSUER = object()
_ISSUED: weakref.WeakSet = weakref.WeakSet()


def _pin(board: str) -> tuple[Path, int, int]:
    path = kb.kanban_db_path(board=board).resolve(strict=True)
    stat = path.stat()
    if not path.is_file():
        raise ValueError("Kanban database is unavailable")
    return path, stat.st_dev, stat.st_ino


@contextmanager
def _connect(board: str, pin: tuple[Path, int, int]):
    if _pin(board) != pin:
        raise ValueError("Kanban database changed")
    conn = sqlite3.connect(pin[0].as_uri() + "?mode=rw", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if _pin(board) != pin:
            raise ValueError("Kanban database changed")
        yield conn
    finally:
        conn.close()


class KanbanGrant:
    def __init__(self, issuer, *, board, pin, task, run, claim, backend, workspace, assignee, owner, prompt, model,
                 owner_guard: Callable[[], None]):
        if issuer is not _ISSUER:
            raise ValueError("Kanban grant must be issued by gateway admission")
        self.board, self.pin, self.task, self.run, self.claim = board, pin, task, run, claim
        self.backend, self.workspace, self.assignee, self.owner = backend, workspace, assignee, owner
        self.prompt, self.model = prompt, model
        self._owner_guard = owner_guard
        self._cancelled = False
        self.step_id = "kanban-" + uuid.uuid4().hex
        self._pid, self._used, self._worker = os.getpid(), False, None
        self._lock = threading.Lock()
        _ISSUED.add(self)

    def __reduce__(self):
        raise TypeError("Kanban grants cannot be serialized")

    def _identity(self):
        if self not in _ISSUED or self._pid != os.getpid():
            raise ValueError("unverified Kanban grant")

    def begin(self, step: StepSpec):
        with self._lock:
            self._identity()
            if (self._cancelled or self._used or step.task_id != self.step_id or step.task_id == self.task
                    or step.harness != self.backend or step.session_id is not None
                    or step.cwd.resolve(strict=True) != self.workspace or step.prompt != self.prompt
                    or step.role != "executor" or step.agent_type is not None or step.output_schema is not None
                    or step.model != self.model or step.effort is not None
                    or type(step.hard_timeout) is not int or step.hard_timeout <= 0):
                raise ValueError("Kanban grant does not authorize this new step")
            with _connect(self.board, self.pin) as conn:
                self._require(conn)
            self.check_owner()
            self._used = True

    def check_owner(self) -> None:
        """Authorize launch boundaries only; lease and cleanup must survive a route change."""
        self._identity()
        self._owner_guard()

    def _require(self, conn, *, alive=True):
        row = conn.execute(
            "SELECT t.status, t.current_run_id, t.claim_lock, t.claim_expires, t.assignee, t.workspace_path, "
            "t.worker_pid, t.worker_started_at, r.status AS run_status, r.claim_lock AS run_claim, "
            "r.claim_expires AS run_expires, r.profile AS run_assignee, r.worker_pid AS run_pid, "
            "r.worker_started_at AS run_fingerprint FROM tasks t JOIN task_runs r "
            "ON r.id = t.current_run_id AND r.task_id = t.id WHERE t.id = ?", (self.task,),
        ).fetchone()
        if (row is None or row["status"] != "running" or row["run_status"] != "running"
                or row["current_run_id"] != self.run or row["claim_lock"] != self.claim
                or row["run_claim"] != self.claim or row["assignee"] != self.assignee
                or row["run_assignee"] != self.assignee
                or not isinstance(row["claim_expires"], int) or row["claim_expires"] <= time.time()
                or not isinstance(row["run_expires"], int) or row["run_expires"] <= time.time()
                or not row["workspace_path"] or Path(row["workspace_path"]).resolve(strict=True) != self.workspace):
            raise ValueError("Kanban run, claim, expiry or assignee changed")
        worker = (row["worker_pid"], row["worker_started_at"])
        run_worker = (row["run_pid"], row["run_fingerprint"])
        expected = self._worker or (None, None)
        if worker != expected or run_worker != expected:
            raise ValueError("Kanban worker ownership changed")
        if alive and self._worker and (not kb._pid_alive(self._worker[0])
                                      or _process_fingerprint(self._worker[0]) != self._worker[1]):
            raise ValueError("Kanban worker identity is no longer verifiable")

    def before_spawn(self):
        self._identity()
        if self._cancelled or not self._used or self._worker is not None:
            raise ValueError("Kanban grant cannot launch again")
        with _connect(self.board, self.pin) as conn:
            self._require(conn)

    def publish(self, pid: int):
        """Fence both stock rows and the event together; no event on a failed CAS."""
        with self._lock:
            self.before_spawn()
            fingerprint = _process_fingerprint(pid) if type(pid) is int and pid > 0 else None
            if not fingerprint or fingerprint == UNVERIFIED_WORKER_FINGERPRINT:
                raise ValueError("Kanban worker PID cannot be verified")
            with _connect(self.board, self.pin) as conn, kb.write_txn(conn):
                self._require(conn)
                if _process_fingerprint(pid) != fingerprint:
                    raise ValueError("Kanban worker identity changed before publication")
                self.check_owner()
                conn.execute("UPDATE tasks SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                             (pid, fingerprint, self.task))
                conn.execute("UPDATE task_runs SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                             (pid, fingerprint, self.run))
                kb._append_event(conn, self.task, "spawned", {"pid": pid, "started_at": fingerprint}, run_id=self.run)
                self._refresh(conn)
            self._worker = pid, fingerprint

    def check_current(self):
        self._identity()
        if self._worker is None:
            raise ValueError("Kanban launch has no verified worker")
        with _connect(self.board, self.pin) as conn:
            self._require(conn)

    def _refresh(self, conn):
        now = int(time.time())
        expires = now + kb._resolve_claim_ttl_seconds(None)
        conn.execute("UPDATE tasks SET claim_expires = ?, last_heartbeat_at = ? WHERE id = ?",
                     (expires, now, self.task))
        conn.execute("UPDATE task_runs SET claim_expires = ?, last_heartbeat_at = ? WHERE id = ?",
                     (expires, now, self.run))

    def refresh(self):
        """Lease-only liveness, never a progress event or permission to resurrect an expired claim."""
        self._identity()
        if self._worker is None:
            raise ValueError("Kanban launch has no verified worker")
        with _connect(self.board, self.pin) as conn, kb.write_txn(conn):
            self._require(conn)
            self._refresh(conn)

    def settle(self, pid: int, returncode: int | None):
        """Called only after Run.close reaped this launch; return to the nonspawnable manual lane."""
        self._identity()
        if self._worker is None:
            return
        fingerprint = _process_fingerprint(pid)
        if (pid != self._worker[0] or returncode is None
                or (kb._pid_alive(pid) and (not fingerprint or fingerprint == self._worker[1]))):
            raise ValueError("cannot settle a worker that has not ended")
        with _connect(self.board, self.pin) as conn, kb.write_txn(conn):
            self._require(conn, alive=False)
            kb._end_run(conn, self.task, outcome="interrupted", status="interrupted",
                        summary="Harness ended; explicit orchestrator review required",
                        metadata={"exit_status": returncode, "harness_step": self.step_id})
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, claim_expires = NULL, "
                         "worker_pid = NULL, worker_started_at = NULL WHERE id = ?", (self.task,))
            # The worker is already reaped: no terminal-worker sweep may signal its recycled PID.
            conn.execute("UPDATE task_runs SET worker_pid = NULL, worker_started_at = NULL WHERE id = ?", (self.run,))
            kb._append_event(conn, self.task, "harness_manual_review", {"exit_status": returncode}, run_id=self.run)

    def cancel(self):
        with self._lock:
            self._cancelled = True

    def release_unstarted(self):
        """Scheduling/preflight failure is not a launch; release only our still-unspawned claim."""
        with self._lock:
            self._identity()
            if self._worker is not None:
                return
            with _connect(self.board, self.pin) as conn, kb.write_txn(conn):
                self._require(conn)
                kb._end_run(conn, self.task, outcome="interrupted", status="interrupted",
                            summary="Harness not started; explicit orchestrator review required")
                conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, claim_expires = NULL "
                             "WHERE id = ?", (self.task,))

    def binding_fields(self) -> dict:
        self.check_current()
        worker = self._worker
        if worker is None:
            raise ValueError("Kanban launch has no verified worker")
        self.check_owner()
        return {"board": self.board, "task": self.task, "run": self.run, "claim": self.claim, "board_db": str(self.pin[0]),
                "board_identity": f"{self.pin[1]}:{self.pin[2]}", "worker_pid": worker[0],
                "worker_fingerprint": worker[1]}


def _claim(board: str, task: str, backend: str, workspace: Path, assignee: str,
           owner: tuple[str, str, str], *, owner_guard: Callable[[], None], pin: tuple[Path, int, int],
           model: str | None = None) -> KanbanGrant:
    if assignee != MANUAL_ASSIGNEE:
        raise ValueError("only the reserved manual lane can be claimed")
    token = kb._host_prefix() + "harness-" + uuid.uuid4().hex
    with _connect(board, pin) as conn:
        card = kb.get_task(conn, task)
        if (card is None or card.status != "ready" or card.assignee != assignee or card.claim_lock is not None
                or card.worker_pid is not None or not card.workspace_path
                or Path(card.workspace_path).resolve(strict=True) != workspace):
            raise ValueError("Kanban card is not ready in the configured workspace/assignee")
        card = kb.claim_task(conn, task, claimer=token, expect_assignee=assignee)
        if card is None or card.claim_lock != token or not card.current_run_id:
            raise ValueError("Kanban claim CAS lost")
        grant = KanbanGrant(_ISSUER, board=board, pin=pin, task=task, run=card.current_run_id, claim=token,
                            backend=backend, workspace=workspace, assignee=assignee, owner=owner,
                            prompt=card.body or card.title, model=model, owner_guard=owner_guard)
        grant._require(conn)
        return grant
