"""kanban-heartbeat Task 5, asking half: the ask port, adoption of owners' needs_input blocks, delivery with
quiet hours, the digest and one reminder (REQ-009, REQ-010, REQ-011, REQ-017, NFR-004). Boards are built with
stock ``kanban_db`` calls on a temporary HERMES_HOME; the frozen clock drives ``Tick.now``."""

import dataclasses
import re

import pytest
from kh_ask_fakes import journal, qid_of, question_lines, rows
from kh_contract_board import STALE, Board, kb
from kh_contract_harness import RecordingContext
from kh_contract_checks_owners import SECRET

ASK = {"policy": {"stranded_in_ready": "ask_human"}}
ARCHIVE = {"policy": {"stranded_in_ready": "archive"}}


def test_approval_blocks_needs_input_stores_one_row_and_prints_one_line_once(hb_env, load_plugin):
    board = Board(hb_env)
    hb_env.clock.at(0, 11)
    task_id = board.create("archive candidate")
    hb_env.clock.at(0, 12)

    first = load_plugin(ARCHIVE).tick()
    hb_env.clock.at(0, 12, 10)
    second = load_plugin(ARCHIVE).tick()

    assert board.asked(task_id)
    held = rows(hb_env)
    assert len(held) == 1 and held[0][2] == task_id and held[0][4] == "archive" and held[0][5] == 1
    assert re.fullmatch(r"[a-z0-9]{6,}", held[0][0])
    lines = question_lines(first, board, task_id)
    assert len(lines) == 1 and lines[0].endswith("/kanban-ask %s" % held[0][0])
    assert task_id in lines[0] and "archive candidate" in lines[0] and "default" in lines[0]
    assert question_lines(second, board, task_id) == []


def test_second_ask_on_a_task_adds_no_row_and_one_journal_row(hb_env):
    from heartbeat import questions
    from kh_fakes import _tick

    board = Board(hb_env)
    task_id = board.create("asked twice")
    tick = _tick(hb_env)

    questions.ask(board.conn, board.task(task_id), "asked twice: first", tick)
    questions.ask(board.conn, board.task(task_id), "asked twice: second", tick)

    assert [(r[2], r[3]) for r in rows(hb_env)] == [(task_id, "asked twice: first")]
    assert [a for a, _r in journal(hb_env, task_id)] == ["ask_held"]
    assert board.asked(task_id)


def test_question_in_quiet_hours_is_held_then_one_morning_digest_holds_it_once(hb_env, load_plugin):
    board = Board(hb_env)
    hb_env.clock.at(0, 21)
    task_id = board.create("night question")

    hb_env.clock.at(0, 23, 30)
    night = load_plugin(ASK).tick()
    hb_env.clock.at(1, 9)
    digest = load_plugin(ASK).tick()
    hb_env.clock.at(1, 9, 10)
    after = load_plugin(ASK).tick()

    assert board.asked(task_id) and len(rows(hb_env)) == 1
    assert question_lines(night, board, task_id) == []
    assert len(question_lines(digest, board, task_id)) == 1
    assert "digest" in digest.lower()
    assert question_lines(after, board, task_id) == []


def test_quiet_hours_come_from_config(hb_env, load_plugin):
    board = Board(hb_env)
    hb_env.clock.at(0, 11)
    task_id = board.create("lunch question")
    settings = dict(ASK, quiet_hours={"start": "12:00", "end": "13:00"})

    hb_env.clock.at(0, 12, 30)
    held = load_plugin(settings).tick()
    hb_env.clock.at(0, 13, 5)
    digest = load_plugin(settings).tick()

    assert question_lines(held, board, task_id) == []
    assert len(question_lines(digest, board, task_id)) == 1


def test_unanswered_question_is_reminded_once_after_24h_under_the_same_qid(hb_env, load_plugin):
    board = Board(hb_env)
    hb_env.clock.at(0, 11)
    task_id = board.create("unanswered")
    outs = {}
    for when in ((0, 12, 0), (0, 12, 10), (1, 12, 5), (1, 12, 15), (2, 12, 10)):
        hb_env.clock.at(*when)
        outs[when] = load_plugin(ASK).tick()

    first = qid_of(outs[(0, 12, 0)], board, task_id)
    reminder = question_lines(outs[(1, 12, 5)], board, task_id)
    assert first and question_lines(outs[(0, 12, 10)], board, task_id) == []
    assert len(reminder) == 1 and "remind" in reminder[0].lower()
    assert qid_of(outs[(1, 12, 5)], board, task_id) == first
    assert all(question_lines(outs[w], board, task_id) == [] for w in ((1, 12, 15), (2, 12, 10)))
    assert [r[7] for r in rows(hb_env)] == [1]


def test_owner_needs_input_block_is_adopted_delivered_and_closed_once_lifted(hb_env, load_plugin):
    board = Board(hb_env)
    hb_env.clock.at(0, 11)
    task_id = board.needs_input("owner asks", "which database should I migrate?", assignee="team-alpha")
    hb_env.clock.at(0, 11, 10)

    out = load_plugin().tick()
    hb_env.clock.at(0, 11, 20)
    again = load_plugin().tick()

    lines = question_lines(out, board, task_id)
    assert len(lines) == 1 and "which database should I migrate?" in lines[0]
    assert qid_of(out, board, task_id) == rows(hb_env)[0][0]
    assert question_lines(again, board, task_id) == []
    assert len(rows(hb_env)) == 1

    kb().unblock_task(board.conn, task_id)
    hb_env.clock.at(0, 11, 30)
    load_plugin().tick()
    assert rows(hb_env)[0][5] == 0


def test_token_in_the_question_text_is_masked_in_the_printed_line(hb_env, load_plugin):
    board = Board(hb_env)
    task_id = board.needs_input("api version", "which API version? token %s" % SECRET)
    hb_env.clock.advance(600)

    out = load_plugin().tick()

    assert len(question_lines(out, board, task_id)) == 1
    assert "which API version" in out
    assert SECRET not in out
    assert SECRET not in rows(hb_env)[0][3]


def test_third_death_of_the_executor_ends_as_a_needs_input_question(hb_env, load_plugin):
    board = Board(hb_env)
    task_id = board.dead("flaky executor")
    outs = []
    for _death in range(3):
        hb_env.clock.advance(STALE)
        outs.append(load_plugin().tick())
        if board.task(task_id).status == "ready":
            board.reclaim_by_dispatcher(task_id)

    assert board.asked(task_id)
    assert [len(question_lines(o, board, task_id)) for o in outs] == [0, 0, 1]
    assert [r[4] for r in rows(hb_env)] == ["ask_human"]


def test_empty_tick_creates_no_store(hb_env, load_plugin):
    Board(hb_env).create("fresh task")

    out = load_plugin().tick()

    assert out.strip() == ""
    assert not (hb_env.state / "heartbeat.db").exists()


def test_ask_on_a_running_task_reclaims_its_worker_before_the_block(hb_env, monkeypatch):
    from heartbeat import questions
    from kh_fakes import _tick

    board, k, calls = Board(hb_env), kb(), []
    task_id = board.claimed("live worker")
    board.conn.execute("UPDATE tasks SET worker_pid = 999999 WHERE id = ?", (task_id,))
    reclaim, block = k.reclaim_task, k.block_task
    monkeypatch.setattr(k, "reclaim_task", lambda conn, tid, reason=None: calls.append("reclaim") or reclaim(
        conn, tid, reason=reason, signal_fn=lambda *a, **kw: calls.append("signal")))
    monkeypatch.setattr(k, "block_task", lambda conn, tid, **kw: calls.append("block") or block(conn, tid, **kw))

    questions.ask(board.conn, board.task(task_id), "live worker: which branch?", _tick(hb_env))

    assert calls[0] == "reclaim" and calls[-1] == "block" and board.asked(task_id)
    assert board.conn.execute("SELECT worker_pid FROM tasks WHERE id = ?", (task_id,)).fetchone()[0] is None
    assert [r[2] for r in rows(hb_env)] == [task_id]


def test_a_new_needs_input_after_another_block_gets_a_new_qid_and_closes_the_old(hb_env, load_plugin):
    from heartbeat import questions
    from kh_fakes import _tick

    board, k = Board(hb_env), kb()
    task_id = board.needs_input("re-blocked", "first question?")
    hb_env.clock.advance(600)
    first = qid_of(load_plugin().tick(), board, task_id)
    k.unblock_task(board.conn, task_id)
    k.block_task(board.conn, task_id, reason="no gpu", kind="capability")
    k.unblock_task(board.conn, task_id)
    k.block_task(board.conn, task_id, reason="second question?", kind="needs_input")

    questions.adopt(board.conn, "default", _tick(hb_env))

    held = rows(hb_env)
    assert first and [(r[0] == first, r[5]) for r in held] == [(True, 0), (False, 1)]
    assert "second question?" in held[1][3]


def test_a_raising_redactor_leaves_the_question_undelivered(hb_env):
    from heartbeat import questions
    from kh_fakes import _tick

    class Broken(RecordingContext):
        def redact_text(self, text, *, force=False):
            raise RuntimeError("redactor down")

    board = Board(hb_env)
    task_id = board.create("masked later")
    tick = _tick(hb_env)
    questions.ask(board.conn, board.task(task_id), "masked later: why?", tick)

    with pytest.raises(RuntimeError):
        questions.deliver(dataclasses.replace(tick, ctx=Broken()))

    assert [r[6] for r in rows(hb_env)] == [None]


def test_a_multi_line_reason_is_delivered_on_one_line_with_its_qid(hb_env):
    from heartbeat import questions
    from kh_fakes import _tick

    board = Board(hb_env)
    task_id = board.create("two lines")
    tick = _tick(hb_env)
    questions.ask(board.conn, board.task(task_id), "two lines: first\nsecond", tick)

    out = questions.deliver(tick)

    assert len(out) == 1 and "\n" not in out[0] and "first second" in out[0]
    assert out[0].endswith("/kanban-ask %s" % rows(hb_env)[0][0])


def test_an_out_of_range_quiet_window_uses_the_default_one(hb_env):
    from heartbeat import questions
    from kh_fakes import _tick

    tick = _tick(hb_env, {"quiet_hours": {"start": "25:00", "end": "09:00"}})

    assert questions.quiet(tick, hb_env.clock.at(0, 23, 30))
    assert not questions.quiet(tick, hb_env.clock.at(0, 12))
