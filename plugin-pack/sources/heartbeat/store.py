"""The heartbeat's own state: SQLite at ``<Hermes root>/heartbeat/heartbeat.db`` (shared by every profile, like
the kanban boards) with the ``journal``, ``action_counts`` and ``questions`` tables. Parameterised SQL only; the file is created on first use, so a
tick that finds nothing writes nothing."""

from __future__ import annotations

import contextlib
import sqlite3
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, board TEXT NOT NULL, task_id TEXT NOT NULL,
    action TEXT NOT NULL, reason TEXT NOT NULL, source TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS action_counts (
    board TEXT NOT NULL, task_id TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS action_counts_task ON action_counts (board, task_id, ts);
CREATE TABLE IF NOT EXISTS questions (
    qid TEXT PRIMARY KEY, board TEXT NOT NULL, task_id TEXT NOT NULL, text TEXT NOT NULL,
    action TEXT NOT NULL, open INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL,
    delivered REAL, reminded INTEGER NOT NULL DEFAULT 0, anchor TEXT);
CREATE TABLE IF NOT EXISTS silence_notices (
    board TEXT NOT NULL, task_id TEXT NOT NULL, run_id TEXT NOT NULL, claim TEXT NOT NULL, event_id INTEGER NOT NULL,
    reported INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (board, task_id, run_id, claim, event_id));
CREATE TABLE IF NOT EXISTS tracked_runs (
    attempt TEXT PRIMARY KEY, backend TEXT NOT NULL, worker TEXT NOT NULL, worker_session TEXT NOT NULL,
    profile TEXT NOT NULL, route TEXT NOT NULL, owner_session TEXT NOT NULL,
    board TEXT NOT NULL, task TEXT NOT NULL, run INTEGER, claim TEXT NOT NULL,
    board_db TEXT NOT NULL DEFAULT '', board_identity TEXT NOT NULL DEFAULT '',
    worker_pid INTEGER, worker_fingerprint TEXT NOT NULL DEFAULT '',
    last_progress REAL NOT NULL, phase TEXT NOT NULL DEFAULT 'watch', changed REAL NOT NULL,
    incident TEXT, reason TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS tracked_runs_card ON tracked_runs (board, task, run);
CREATE INDEX IF NOT EXISTS tracked_runs_worker ON tracked_runs (profile, backend, worker);
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._ready = False

    @contextlib.contextmanager
    def connect(self):
        """One transaction on the store; the schema is created on the first connection."""
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        try:
            with conn:
                if not self._ready:
                    conn.executescript(_SCHEMA)
                    conn.execute("BEGIN IMMEDIATE")
                    columns = {row[1] for row in conn.execute("PRAGMA table_info(tracked_runs)")}
                    for column in ("board_db", "board_identity", "worker_fingerprint"):
                        if column not in columns:
                            conn.execute(f"ALTER TABLE tracked_runs ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
                    if "worker_pid" not in columns:
                        conn.execute("ALTER TABLE tracked_runs ADD COLUMN worker_pid INTEGER")
                    conn.commit()
                    self._ready = True
                yield conn
        finally:
            conn.close()

    def journal(self, board: str, task_id: str, action: str, reason: str, source: str) -> None:
        with self.connect() as conn:
            conn.execute("INSERT INTO journal (ts, board, task_id, action, reason, source) VALUES (?, ?, ?, ?, ?, ?)",
                         (time.time(), board, task_id, action, reason, source))

    def journal_rows(self) -> int:
        with self.connect() as conn:
            return int(conn.execute("SELECT count(*) FROM journal").fetchone()[0])

    def count_action(self, board: str, task_id: str) -> None:
        with self.connect() as conn:
            conn.execute("INSERT INTO action_counts (board, task_id, ts) VALUES (?, ?, ?)", (board, task_id, time.time()))

    def actions_since(self, board: str, task_id: str, *, hours: float = 24) -> int:
        """Automatic actions on one task in the last ``hours`` (the 3-per-24h limit, REQ-007)."""
        with self.connect() as conn:
            row = conn.execute("SELECT count(*) FROM action_counts WHERE board = ? AND task_id = ? AND ts > ?",
                               (board, task_id, time.time() - hours * 3600)).fetchone()
        return int(row[0])
