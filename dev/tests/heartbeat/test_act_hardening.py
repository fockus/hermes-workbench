"""kanban-heartbeat Task 4 hardening of the single executor (review rounds 1-2): stop on a running card,
a failing stock call, store or comment write, secrets in the record, and the shipped human-question rows."""

import os
import sqlite3

import pytest
from kh_contract_board import STALE, Board, kb
from kh_fakes import Asked, _finding, _journal, _run_tick, _tick

MIN = 60


def test_stop_on_a_running_card_reclaims_the_worker_before_blocking(hb_env, monkeypatch):
    board, calls = Board(hb_env), []
    task_id = board.cycling("looping run")
    reclaim = kb().reclaim_task
    monkeypatch.setattr(kb(), "reclaim_task", lambda conn, tid, **k: calls.append(tid) or reclaim(conn, tid, **k))

    _run_tick(hb_env)

    assert calls == [task_id]
    assert (board.task(task_id).status, board.task(task_id).block_kind) == ("blocked", "capability")


def test_stop_whose_reclaim_fails_becomes_a_question_and_leaves_the_card_running(hb_env, monkeypatch):
    from heartbeat import act

    board, asked = Board(hb_env), Asked()
    task_id = board.cycling("looping run")
    monkeypatch.setattr(kb(), "reclaim_task", lambda *a, **k: False)

    _run_tick(hb_env, executor=act.Executor(ask=asked))

    assert board.task(task_id).status == "running" and [t for t, _q in asked.calls] == [task_id]
    ((_t, action, reason, _s),) = _journal(hb_env)
    assert action == "ask_human" and "could not be reclaimed" in reason


SECRET = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef0123"


def test_secret_in_the_title_is_masked_in_comment_journal_and_question(hb_env):
    from heartbeat import act

    board, asked = Board(hb_env), Asked()
    task_id = board.create("rotate %s" % SECRET)
    hb_env.clock.advance(40 * MIN)

    _run_tick(hb_env, executor=act.Executor(ask=asked))

    assert [t for t, _q in asked.calls] == [task_id] and SECRET not in asked.calls[0][1]
    assert board.hb_comments(task_id) and all(SECRET not in c for c in board.hb_comments(task_id))
    assert _journal(hb_env) and all(SECRET not in r for _t, _a, r, _s in _journal(hb_env))


def test_action_is_counted_even_when_its_comment_write_fails(hb_env, monkeypatch):
    from heartbeat import act, policy

    board = Board(hb_env)
    task_id = board.dead("dead executor")
    hb_env.clock.advance(STALE)
    decision = policy.decide(_finding(hb_env, board, task_id, "stale_running"), 0)

    def busy(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(kb(), "add_comment", busy)
    with pytest.raises(sqlite3.OperationalError):
        act.Executor().apply(board.conn, decision, _tick(hb_env))

    assert board.task(task_id).status == "ready"
    assert _tick(hb_env).store.actions_since("default", task_id) == 1


def test_unanswered_owner_question_reaches_the_ask_port_over_stuck_in_blocked(hb_env):
    from heartbeat import act

    board, asked = Board(hb_env), Asked()
    task_id = board.needs_input("owner question", "which branch?")
    hb_env.clock.advance(25 * 3600)

    _run_tick(hb_env, executor=act.Executor(ask=asked))

    assert [t for t, _q in asked.calls] == [task_id] and "which branch?" in asked.calls[0][1]


def test_stock_call_that_raises_becomes_a_question_instead_of_aborting(hb_env, monkeypatch):
    from heartbeat import act, policy

    board, asked = Board(hb_env), Asked()
    task_id = board.dead("dead executor")
    hb_env.clock.advance(STALE)
    decision = policy.decide(_finding(hb_env, board, task_id, "stale_running"), 0)

    def changed(*a, **k):
        raise RuntimeError("task is claimed")

    monkeypatch.setattr(kb(), "reclaim_task", changed)
    result = act.Executor(ask=asked).apply(board.conn, decision, _tick(hb_env))

    assert result == "asked" and [t for t, _q in asked.calls] == [task_id]
    ((_t, action, reason, _s),) = _journal(hb_env)
    assert action == "ask_human" and "RuntimeError" in reason


def test_stock_kinds_without_an_automatic_fix_are_human_questions():
    from heartbeat import policy

    rows = policy.shipped()

    assert rows["hallucinated_cards"] == rows["triage_aux_unavailable"] == rows["prose_phantom_refs"] == "ask_human"


def test_stop_on_a_running_card_with_an_unverified_worker_is_a_question_and_keeps_the_claim(hb_env):
    from heartbeat import act

    board, asked = Board(hb_env), Asked()
    task_id = board.cycling("looping run")
    board.conn.execute("UPDATE tasks SET worker_pid = ?, worker_started_at = 'unverified' WHERE id = ?",
                       (os.getpid(), task_id))
    board.conn.commit()
    claim = board.task(task_id).claim_lock

    _run_tick(hb_env, executor=act.Executor(ask=asked))

    assert (board.task(task_id).status, board.task(task_id).claim_lock) == ("running", claim)
    assert [t for t, _q in asked.calls] == [task_id]
    ((_t, action, reason, _s),) = _journal(hb_env)
    assert action == "ask_human" and "no verified fingerprint" in reason


def test_unwritable_store_count_means_the_stock_call_is_never_made(hb_env, monkeypatch):
    from heartbeat import act, policy
    from heartbeat.store import Store

    board, called = Board(hb_env), []
    task_id = board.dead("dead executor")
    hb_env.clock.advance(STALE)
    decision = policy.decide(_finding(hb_env, board, task_id, "stale_running"), 0)
    monkeypatch.setattr(kb(), "reclaim_task", lambda *a, **k: called.append(a) or True)

    def full(*a, **k):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Store, "count_action", full)
    with pytest.raises(sqlite3.OperationalError):
        act.Executor().apply(board.conn, decision, _tick(hb_env))

    assert called == [] and board.task(task_id).status == "running"
