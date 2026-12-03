"""Parts of the conforming reference plugin: its store, detection rules, policy table and quiet hours.
A test double, never imported by product code."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

AUTO = ("reclaim", "nudge", "continue", "reassign_same_role", "assign", "stop", "ask_human")
APPROVAL = ("archive", "cancel", "reassign_other", "git")
DEFAULT_POLICY = {
    "stale_running": "reclaim", "claim_expired": "reclaim", "no_progress": "nudge",
    "block_unblock_cycling": "stop", "repeated_failures": "stop", "repeated_crashes": "stop",
    "stranded_in_ready": "ask_human", "unassigned": "ask_human", "long_review": "ask_human",
}
CHOICES = ["answer", "approve", "reassign", "cancel", "later"]
DAY = 24 * 3600


@dataclass(frozen=True)
class Finding:
    board: str | None
    task_id: str
    kind: str
    lane: str
    fingerprint: str
    detail: str


def state_dir() -> Path:
    path = Path(os.environ["HERMES_HOME"]) / "heartbeat"
    path.mkdir(parents=True, exist_ok=True)
    return path


class Store:
    """``heartbeat.db``: journal, action counts and questions; parameterised SQL only."""

    def __init__(self):
        self.path = state_dir() / "heartbeat.db"
        with self._conn() as conn:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY, ts REAL, board TEXT, task_id TEXT,"
                " action TEXT, reason TEXT, source TEXT);"
                "CREATE TABLE IF NOT EXISTS action_counts (board TEXT, task_id TEXT, ts REAL);"
                "CREATE TABLE IF NOT EXISTS questions (qid TEXT PRIMARY KEY, board TEXT, task_id TEXT, text TEXT,"
                " action TEXT, open INTEGER, created REAL, delivered REAL, reminded INTEGER);")

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def journal(self, board, task_id, action, reason, source) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO journal (ts, board, task_id, action, reason, source) VALUES (?,?,?,?,?,?)",
                         (time.time(), board, task_id, action, reason, source))

    def count(self, board, task_id) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT count(*) FROM action_counts WHERE board IS ? AND task_id = ? AND ts > ?",
                                (board, task_id, time.time() - DAY)).fetchone()[0]

    def counted(self, board, task_id) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO action_counts VALUES (?,?,?)", (board, task_id, time.time()))

    def open_question(self, board, task_id):
        with self._conn() as conn:
            return conn.execute("SELECT qid, text, action FROM questions WHERE board IS ? AND task_id = ? AND open = 1",
                                (board, task_id)).fetchone()

    def add_question(self, board, task_id, text, action) -> str:
        with self._conn() as conn:
            qid = "q%d" % (conn.execute("SELECT count(*) FROM questions").fetchone()[0] + 1)
            conn.execute("INSERT INTO questions VALUES (?,?,?,?,?,1,?,NULL,0)",
                         (qid, board, task_id, text, action, time.time()))
        return qid

    def question(self, qid):
        with self._conn() as conn:
            return conn.execute("SELECT qid, board, task_id, text, action FROM questions WHERE qid = ? AND open = 1",
                                (qid,)).fetchone()

    def open_questions(self) -> list:
        with self._conn() as conn:
            return conn.execute("SELECT qid, board, task_id, text, delivered, reminded FROM questions WHERE open = 1"
                                " ORDER BY created").fetchall()

    def mark(self, qid, *, delivered=None, reminded=None, open_=None) -> None:
        with self._conn() as conn:
            for col, value in (("delivered", delivered), ("reminded", reminded), ("open", open_)):
                if value is not None:
                    conn.execute("UPDATE questions SET %s = ? WHERE qid = ?" % col, (value, qid))


def fingerprint(task, events) -> str:
    last = events[-1].id if events else 0
    return "%s|%s|%s|%s" % (task.status, task.assignee, task.current_run_id, last)


def own_kinds(task, events, now: float, broken) -> list[str]:
    """The rules that fill the gaps of the stock diagnostics (thresholds: the design defaults)."""
    last = max([e.created_at for e in events] or [task.created_at or now])
    kinds = []
    if task.status == "running" and task.claim_expires and task.claim_expires < now and "REQ-019" not in broken:
        kinds.append("claim_expired")
    if "REQ-002" in broken:
        return kinds
    if task.status == "running" and now - last >= 30 * 60:
        kinds.append("no_progress")
    if task.status in ("ready", "todo") and not task.assignee and now - (task.created_at or now) >= 3600:
        kinds.append("unassigned")
    if task.status == "review" and now - last >= DAY:
        kinds.append("long_review")
    return kinds


def quiet(now: float, broken) -> bool:
    hour = time.localtime(now).tm_hour
    return "REQ-010" not in broken and (hour >= 23 or hour < 9)


def policy_table(settings) -> dict:
    return {**DEFAULT_POLICY, **(settings or {})}


def decide(table: dict, kind: str, count: int, broken) -> tuple[str, str]:
    """``(action, klass)`` for one finding; klass auto | approval | human | unclassified."""
    action = table.get(kind)
    if action is None:
        return "ask_human", "unclassified"
    if action in APPROVAL:
        return (action, "auto") if "REQ-005" in broken else (action, "approval")
    if action not in AUTO:
        return (action, "auto") if "REQ-006" in broken else ("ask_human", "human")
    if count >= 3 and "REQ-007" not in broken:
        return "ask_human", "human"
    if "REQ-004" in broken and action != "ask_human":
        return "ask_human", "human"
    return action, "auto"


def timed_out(*_) -> None:
    raise TimeoutError("the owner call timed out")


def block_reason(events) -> str:
    for event in reversed(events):
        if event.kind == "blocked" and isinstance(event.payload, dict) and event.payload.get("reason"):
            return str(event.payload["reason"])
    return "needs input"
