"""Durable state machine for non-destructive escalation; cron performs no delivery to agents."""

from __future__ import annotations

import dataclasses
import sqlite3
import uuid
from dataclasses import dataclass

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
            "owner_session, board, task, run, claim, last_progress, changed) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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


def fresh(store: Store, item: Incident) -> bool:
    observed = _bound_activity(item.binding)
    if observed is None or observed[1] > item.last_progress:
        return False
    with store.connect() as conn:
        return conn.execute("SELECT 1 FROM tracked_runs WHERE attempt = ? AND version = ?",
                            (item.binding.attempt, item.version)).fetchone() is not None


def _bound_activity(binding: Binding) -> tuple[int, float] | None:
    if not binding.board:
        return (0, 0.0)
    return _card_activity(binding.board, binding.task, str(binding.run), binding.claim)


def _card_activity(board: str, task: str, run: str, claim: str) -> tuple[int, float] | None:
    from hermes_cli import kanban_db as kb  # pyright: ignore[reportMissingImports]  # supplied by Hermes

    from .tick import _open_board

    with _open_board(board) as conn:
        if conn is None:
            return None
        card = kb.get_task(conn, task)
        if (not card or card.status != "running" or str(card.current_run_id or "") != run
                or (card.claim_lock or "") != claim):
            return None
        return _last_activity(kb.list_events(conn, task))


def advance(tick):
    for item in active(tick.store):
        observed = _bound_activity(item.binding)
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
        if item.phase != "notify" or not fresh(tick.store, item):
            continue
        label = f"{item.binding.board}/{item.binding.task}" if item.binding.board else item.binding.worker
        line = tick.ctx.redact_text(f"[heartbeat] no progress on {label}: {item.reason}; check the run", force=True)
        if move(tick.store, item, "notified", tick.now):
            lines.append(line)
    return lines
