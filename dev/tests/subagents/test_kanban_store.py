"""Astra review round 1 (track A, kanban_store.py:48): a write deferred inside a delegate child's kanban fence
lands on the board it was made for, never on the board that is current when the outbox is flushed."""

import sqlite3
from pathlib import Path

INSERT = ("INSERT INTO subagents_messages (sender, recipient, subagent_id, delivery, text, created_at) "
          "VALUES (?, ?, ?, ?, ?, ?)")


def _texts(path):
    if not path.exists():
        return []
    with sqlite3.connect(path) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'subagents_messages'").fetchone():
            return []
        return [row[0] for row in conn.execute("SELECT text FROM subagents_messages ORDER BY id")]


def test_a_deferred_write_lands_on_its_own_board_after_a_board_switch(hermes, isolated_home, monkeypatch, tmp_path):
    from agent.delegation_context import delegated_child_context
    from subagents.kanban_store import KanbanStore

    first, second = tmp_path / "a" / "kanban.db", tmp_path / "b" / "kanban.db"
    first.parent.mkdir()
    second.parent.mkdir()
    store = KanbanStore()
    monkeypatch.setenv("HERMES_KANBAN_DB", str(first))
    with delegated_child_context("child-1"):
        store.write(INSERT, ("agent", "bob", "sa-1", "steer", "board-a history", 1.0))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(second))

    store.write(INSERT, ("agent", "bob", "sa-2", "steer", "board-b history", 2.0))

    assert _texts(first) == ["board-a history"]
    assert _texts(second) == ["board-b history"]


OLD_NAMES = ("CREATE TABLE subagents_names (name TEXT PRIMARY KEY, subagent_id TEXT NOT NULL, owner_session TEXT NOT "
             "NULL, state TEXT NOT NULL, updated_at REAL NOT NULL)")


def _old_board(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute(OLD_NAMES)
        conn.execute("INSERT INTO subagents_names VALUES ('alpha', 'sa-0-0a0a0a0a', 'main', 'idle', 1.0)")
    _sessions(("main", None))


def _sessions(*rows):
    """Stock's session ancestry (state.db ``sessions``: id, parent_session_id) of the test's HERMES_HOME."""
    from hermes_constants import get_hermes_home

    with sqlite3.connect(Path(get_hermes_home()) / "state.db") as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, parent_session_id TEXT)")
        conn.executemany("INSERT OR REPLACE INTO sessions VALUES (?, ?)", rows)
