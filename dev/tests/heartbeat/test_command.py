"""kanban-heartbeat Task 5, answering half: ``/kanban-ask [qid]`` in the gateway process and the user-approval
path of the executor (REQ-012, REQ-017; REQ-005/006/007 stay green). Boards are stock ``kanban_db`` boards on a
temporary HERMES_HOME; the command runs through ``register(ctx)`` with the recording context of kh_ask_fakes."""

import contextlib
import sqlite3

from kh_ask_fakes import TOKEN, qid_of
from kh_ask_fakes import command as _command
from kh_contract_board import Board, kb
from kh_fakes import _tick

ASK = {"policy": {"stranded_in_ready": "ask_human"}}
ARCHIVE = {"policy": {"stranded_in_ready": "archive"}}


def _row(env, qid):
    with contextlib.closing(sqlite3.connect(env.state / "heartbeat.db")) as conn:
        return conn.execute("SELECT open, delivered, reminded FROM questions WHERE qid = ?", (qid,)).fetchone()


def _sources(env, task_id, action):
    with contextlib.closing(sqlite3.connect(env.state / "heartbeat.db")) as conn:
        return [s for (s,) in conn.execute("SELECT source FROM journal WHERE task_id = ? AND action = ?",
                                           (task_id, action))]


def _asked(env, load_plugin, settings=ASK, title="waiting card", assignee="coder"):
    board = Board(env)
    env.clock.at(0, 11)
    task_id = board.create(title, assignee)
    env.clock.at(0, 12)
    out = load_plugin(settings).tick()
    qid = qid_of(out, board, task_id)
    assert qid and board.asked(task_id)
    return board, task_id, qid


def test_choosing_reassign_comments_unblocks_reassigns_and_closes_the_row(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin)
    board.create("reviewer's other card", "reviewer")

    out, ctx = _command(qid, "reassign", "reviewer")

    task = board.task(task_id)
    assert task.assignee == "reviewer" and task.status == "ready"
    assert any(c.startswith("[heartbeat] reassign_other — ") for c in board.comments(task_id))
    assert "reviewer" in ctx.asked[1][1] and "coder" not in ctx.asked[1][1]
    assert _row(hb_env, qid)[0] == 0
    assert _sources(hb_env, task_id, "reassign_other") == ["user"]


def test_answer_text_comments_unblocks_and_closes(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin)

    out, ctx = _command("%s answer v2" % qid)

    assert any("v2" in c for c in board.comments(task_id))
    assert not board.asked(task_id) and board.task(task_id).status == "ready"
    assert _row(hb_env, qid)[0] == 0
    assert ctx.asked == []


def test_approve_on_an_archive_question_archives_through_the_stock_call_as_user(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin, ARCHIVE, "archive candidate")

    out, _ctx = _command(qid, "approve")

    assert board.task(task_id).status == "archived"
    assert any("approve" in c.lower() for c in board.comments(task_id))
    assert _sources(hb_env, task_id, "archive") == ["user"]
    assert _row(hb_env, qid)[0] == 0


def test_cancel_without_a_stock_call_comments_not_carried_out_and_keeps_the_row(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin)

    out, _ctx = _command(qid, "cancel")

    assert any("not carried out: " in c for c in board.comments(task_id))
    assert "not carried out" in out
    assert board.asked(task_id) and _row(hb_env, qid)[0] == 1


def test_ask_choice_returning_none_prints_the_text_usage(hb_env, load_plugin):
    _board, _task_id, qid = _asked(hb_env, load_plugin)

    out, ctx = _command(qid)

    assert "/kanban-ask %s answer <text>" % qid in out
    assert [c for c in ctx.asked[0][1]] == ["answer", "approve", "reassign", "cancel", "later"]


def test_no_qid_walks_every_open_question(hb_env, load_plugin):
    board, first, q1 = _asked(hb_env, load_plugin)
    second = board.needs_input("owner card", "which branch?")
    hb_env.clock.at(0, 12, 10)
    load_plugin().tick()

    out, ctx = _command("")

    assert len(ctx.asked) == 2 and any("which branch?" in q for q, _c in ctx.asked)
    assert out.count("answer <text>") == 2
    assert board.asked(first) and board.asked(second)


def test_the_question_passed_to_ask_choice_is_masked(hb_env, load_plugin):
    board = Board(hb_env)
    task_id = board.needs_input("owner card", "use key %s?" % TOKEN)
    hb_env.clock.advance(600)
    qid = qid_of(load_plugin().tick(), board, task_id)

    _out, ctx = _command(qid)

    assert "use key" in ctx.asked[0][0] and TOKEN not in ctx.asked[0][0]


def test_unknown_or_closed_qid_prints_one_line(hb_env, load_plugin):
    _board, _task_id, qid = _asked(hb_env, load_plugin)
    _command("%s answer done" % qid)

    closed, _ = _command(qid)
    unknown, ctx = _command("zzzzzz")

    assert len(closed.strip().splitlines()) == 1 and qid in closed
    assert len(unknown.strip().splitlines()) == 1 and "zzzzzz" in unknown
    assert ctx.asked == []


def test_complete_or_unblock_decision_from_the_user_is_still_refused(hb_env, load_plugin):
    from heartbeat import act, detect, policy

    board, task_id, _qid = _asked(hb_env, load_plugin)
    tick = _tick(hb_env)
    for action in ("complete", "unblock"):
        task = board.task(task_id)
        finding = detect.Finding("default", task_id, "user_answer", task.assignee, detect.fingerprint(
            task, kb().list_events(board.conn, task_id)), "the user said so")

        assert act.apply(board.conn, policy.Decision(finding, action, "auto", "the user said so", "user"),
                         tick) == "asked"

    assert board.asked(task_id) and board.task(task_id).status != "done"
    assert len(_sources(hb_env, task_id, "ask_human")) >= 2


def test_later_re_arms_one_reminder_24h_on(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin)
    hb_env.clock.at(0, 18)

    _out, _ctx = _command(qid, "later")
    outs = {}
    for when in ((1, 12, 30), (1, 18, 5), (1, 18, 20), (2, 19)):
        hb_env.clock.at(*when)
        outs[when] = load_plugin(ASK).tick()

    assert _row(hb_env, qid)[0] == 1 and board.asked(task_id)
    assert qid_of(outs[(1, 12, 30)], board, task_id) is None
    assert qid_of(outs[(1, 18, 5)], board, task_id) == qid
    assert qid_of(outs[(1, 18, 20)], board, task_id) is None and qid_of(outs[(2, 19)], board, task_id) is None
