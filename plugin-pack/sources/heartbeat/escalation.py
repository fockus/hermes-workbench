"""Durable state machine for non-destructive escalation; cron performs no delivery to agents."""

from __future__ import annotations

import dataclasses
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import questions
from .store import Store

IDLE = 30 * 60
WINDOW = 20 * 60


@dataclass(frozen=True)
class Binding:
    attempt: str
    backend: str
    worker: str
    worker_session: str
    profile: str
    route: str
    owner_session: str
    board: str = ""
    task: str = ""
    run: int | None = None
    claim: str = ""
    board_db: str = ""
    board_identity: str = ""
    worker_pid: int | None = None
    worker_fingerprint: str = ""

    def __post_init__(self):
        required = (self.attempt, self.backend, self.worker, self.worker_session, self.profile,
                    self.route, self.owner_session)
        if any(not isinstance(value, str) or not value.strip() for value in required):
            raise ValueError("a binding requires an exact backend attempt and owner route")
        if any((self.board, self.task, self.run, self.claim)) and not (
                self.board and self.task and type(self.run) is int and self.run > 0 and self.claim):
            raise ValueError("a board binding requires the exact task, run and claim")


@dataclass(frozen=True)
class Incident:
    binding: Binding
    last_progress: float
    phase: str
    changed: float
    incident: str | None
    reason: str
    version: int


def started(store: Store, binding: Binding, now: float) -> None:
    with store.connect() as conn:
        inserted = conn.execute(
            "INSERT OR IGNORE INTO tracked_runs (attempt, backend, worker, worker_session, profile, route, "
            "owner_session, board, task, run, claim, board_db, board_identity, worker_pid, worker_fingerprint, "
            "last_progress, changed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*dataclasses.astuple(binding), now, now),
        ).rowcount
        if inserted:
            conn.execute("UPDATE tracked_runs SET phase = 'resolved', version = version + 1 WHERE phase != 'resolved'"
                         " AND profile = ? AND backend = ? AND worker = ? AND attempt != ?",
                         (binding.profile, binding.backend, binding.worker, binding.attempt))


def evidence(store: Store, attempt: str, now: float, *, finished: bool = False) -> None:
    if not store.path.is_file():
        return
    with store.connect() as conn:
        conn.execute("UPDATE tracked_runs SET last_progress = ?, phase = ?, changed = ?, incident = NULL, reason = '',"
                     " version = version + 1 WHERE attempt = ? AND phase != 'resolved' AND last_progress <= ?",
                     (now, "resolved" if finished else "watch", now, attempt, now))


def active(store: Store, profile: str | None = None) -> list[Incident]:
    if not store.path.is_file():
        return []
    fields = dataclasses.fields(Binding)
    with store.connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tracked_runs WHERE phase != 'resolved' AND (? IS NULL OR profile = ?)"
                            " ORDER BY changed, attempt", (profile, profile)).fetchall()
    return [Incident(Binding(**{field.name: row[field.name] for field in fields}), row["last_progress"],
                     row["phase"], row["changed"], row["incident"], row["reason"], row["version"]) for row in rows]


def move(store: Store, item: Incident, phase: str, now: float, *, reason=None, incident=None) -> Incident | None:
    why = item.reason if reason is None else reason
    key = item.incident if incident is None else incident
    with store.connect() as conn:
        changed = conn.execute("UPDATE tracked_runs SET phase = ?, changed = ?, reason = ?, incident = ?,"
                               " version = version + 1 WHERE attempt = ? AND version = ?",
                               (phase, now, why, key, item.binding.attempt, item.version)).rowcount
    if not changed:
        return None
    return dataclasses.replace(item, phase=phase, changed=now, reason=why, incident=key, version=item.version + 1)


def fresh(store: Store, item: Incident, *, now: float | None = None) -> bool:
    observed = _bound_activity(item.binding, time.time() if now is None else now)
    if observed is None or observed[1] > item.last_progress:
        return False
    with store.connect() as conn:
        return conn.execute("SELECT 1 FROM tracked_runs WHERE attempt = ? AND version = ?",
                            (item.binding.attempt, item.version)).fetchone() is not None


def _bound_activity(binding: Binding, now: float) -> tuple[int, float] | None:
    if not binding.board:
        return (0, 0.0)
    if (not binding.board_db or not binding.board_identity or type(binding.worker_pid) is not int
            or binding.worker_pid <= 0 or not binding.worker_fingerprint):
        return None  # legacy board receipts lack a full process and database identity
    return _card_activity(binding.board, binding.task, str(binding.run), binding.claim, binding=binding, now=now)


def _card_activity(board: str, task: str, run: str, claim: str, *, binding: Binding | None = None,
                   now: float | None = None) -> tuple[int, float] | None:
    from hermes_cli import kanban_db as kb  # pyright: ignore[reportMissingImports]  # supplied by Hermes

    from .tick import _open_board

    database, identity = (binding.board_db, binding.board_identity) if binding else ("", "")

    def matches() -> bool:
        try:
            path = kb.kanban_db_path(board=board).resolve(strict=True)
            stat = path.stat()
            return str(path) == database and f"{stat.st_dev}:{stat.st_ino}" == identity
        except OSError:
            return False

    if database and not matches():
        return None
    with _open_board(board) as conn:
        if conn is None or (database and not matches()):
            return None
        if database and Path(conn.execute("PRAGMA database_list").fetchone()[2]).resolve() != Path(database):
            return None
        if binding is not None:
            if now is None or not _live_claim(conn, binding, now):
                return None
        else:
            card = kb.get_task(conn, task)
            if (not card or card.status != "running" or str(card.current_run_id or "") != run
                    or (card.claim_lock or "") != claim):
                return None
        return _last_activity(kb.list_events(conn, task))


def _live_claim(conn: sqlite3.Connection, binding: Binding, now: float) -> bool:
    return conn.execute(
        "SELECT 1 FROM tasks t JOIN task_runs r ON r.id = t.current_run_id AND r.task_id = t.id "
        "WHERE t.id = ? AND r.id = ? AND t.claim_lock = ? AND r.claim_lock = t.claim_lock "
        "AND t.status = 'running' AND r.status = 'running' AND r.profile = t.assignee "
        "AND typeof(t.claim_expires) = 'integer' AND t.claim_expires > ? "
        "AND typeof(r.claim_expires) = 'integer' AND r.claim_expires > ? "
        "AND t.worker_pid = ? AND r.worker_pid = t.worker_pid "
        "AND t.worker_started_at = ? AND r.worker_started_at = t.worker_started_at",
        (binding.task, binding.run, binding.claim, now, now, binding.worker_pid, binding.worker_fingerprint),
    ).fetchone() is not None


def advance(tick):
    for item in active(tick.store):
        observed = _bound_activity(item.binding, tick.now)
        if observed is None:
            move(tick.store, item, "resolved", tick.now)
        elif observed[1] > item.last_progress:
            evidence(tick.store, item.binding.attempt, observed[1])
        elif item.phase == "watch" and tick.now - item.last_progress >= IDLE:
            pi = item.binding.backend == "pi"
            move(tick.store, item, "worker_pending" if pi else "wake_pending", tick.now,
                 reason="worker status transport unavailable" if not pi else "", incident=uuid.uuid4().hex)
        elif tick.now - item.changed >= WINDOW:
            if item.phase in ("worker_pending", "worker_sending", "worker_wait"):
                move(tick.store, item, "wake_pending", tick.now, reason="no worker progress")
            elif item.phase in ("wake_pending", "wake_sending", "scheduled", "started"):
                move(tick.store, item, "notify", tick.now, reason="no confirmed orchestrator recovery")


def _last_activity(events: list) -> tuple[int, float]:
    from .detect import progress_events

    latest = max(progress_events(events), key=lambda event: event.id, default=None)
    return (latest.id, float(latest.created_at)) if latest else (0, 0.0)


def silence(tick, board, task, events):
    with tick.store.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO silence_notices (board, task_id, run_id, claim, event_id)"
                     " SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM tracked_runs"
                     " WHERE board = ? AND task = ? AND run = ? AND claim = ? AND phase != 'resolved')",
                     (board, task.id, str(task.current_run_id or ""), task.claim_lock or "", _last_activity(events)[0],
                      board, task.id, task.current_run_id, task.claim_lock))


def notifications(tick):
    if not tick.store.path.is_file() or questions.quiet(tick, tick.now):
        return []
    with tick.store.connect() as conn:
        rows = conn.execute("UPDATE silence_notices SET reported = 1 WHERE reported = 0"
                            " RETURNING board, task_id, run_id, claim, event_id").fetchall()
    lines = [tick.ctx.redact_text(
        f"[heartbeat] no progress on {board}/{task} (run {run or 'unknown'}); no verified owner; claim unchanged",
        force=True) for board, task, run, claim, event in rows
        if (observed := _card_activity(board, task, run, claim)) is not None and observed[0] == event]
    for item in active(tick.store):
        if item.phase != "notify" or not fresh(tick.store, item, now=tick.now):
            continue
        label = f"{item.binding.board}/{item.binding.task}" if item.binding.board else item.binding.worker
        line = tick.ctx.redact_text(f"[heartbeat] no progress on {label}: {item.reason}; check the run", force=True)
        if move(tick.store, item, "notified", tick.now):
            lines.append(line)
    return lines
