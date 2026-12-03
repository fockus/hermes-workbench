"""Workflow agents on the kanban board (workflow-engine REQ-024): a clipped preview never leaks the head of a
credential, and a continued agent's failure is never hidden behind its first call's done card."""

import contextlib
import sqlite3

import pytest

from workflows.board import Board

RUN = "wf-20261123-000000-abc123"
SECRET_URL = "https://deploy:hunter2sekrit@git.example.com/repo.git"


def _agent(index, state, label, agent_id=None, **extra):
    return {"type": "workflow_agent", "index": index, "label": label, "state": state,
            "agentId": agent_id or "wf-agent-%d" % index, **extra}


def _rows(kb):
    path = kb.kanban_db_path(board="workflows")
    with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % path, uri=True)) as conn:
        return conn.execute("SELECT title, body, status, block_kind, result FROM tasks ORDER BY rowid").fetchall()


def test_clipped_preview_and_label_never_keep_the_head_of_a_credential_url():
    kb = pytest.importorskip("hermes_cli.kanban_db")
    pytest.importorskip("agent.redact", reason="the Hermes redactor agent.redact is not importable")
    cut = ("clone " + SECRET_URL)[:30] + "…"  # the runner's 200-char cut, landing before the '@'
    board = Board()

    board.feed(RUN, [_agent(0, "start", cut, promptPreview="x " * 80 + cut)])
    board.feed(RUN, [_agent(0, "done", cut, resultPreview="ok " + cut)])

    ((title, body, status, _, result),) = _rows(kb)
    assert status == "done"
    for text in (title, body, result):
        assert "hunter" not in text and "deploy:" not in text, text


def test_a_continued_agent_that_fails_is_blocked_while_its_first_call_stays_done():
    kb = pytest.importorskip("hermes_cli.kanban_db")
    board = Board(mask=lambda text: text)

    board.feed(RUN, [_agent(0, "start", "writer"), _agent(0, "done", "writer", resultPreview="draft")])
    board.feed(RUN, [_agent(1, "start", "writer", agent_id="wf-agent-0")])
    board.feed(RUN, [_agent(1, "error", "writer", agent_id="wf-agent-0", error="continuation failed")])

    rows = _rows(kb)
    assert [(status, kind) for _, _, status, kind, _ in rows] == [("done", None), ("blocked", "capability")]
