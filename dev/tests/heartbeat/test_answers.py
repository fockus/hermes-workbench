"""KH-ASK fix round: the answer channel under stock Hermes rules - the command name a real PluginContext keeps,
the masked answer, questions on tasks the stock needs_input block cannot move, a re-ask after an answer, the
approve/reassign targets, a named-profile session and a changed ``add_comment`` (REQ-009, REQ-012, REQ-017,
NFR-004, NFR-005)."""

from kh_ask_fakes import TOKEN, command, journal, qid_of, rows
from kh_contract_board import Board, kb
from kh_fakes import _tick

ASK = {"policy": {"stranded_in_ready": "ask_human"}}


def _asked(env, load_plugin, settings=ASK, assignee="coder"):
    board = Board(env)
    env.clock.at(0, 11)
    task_id = board.create("waiting card", assignee)
    env.clock.at(0, 12)
    qid = qid_of(load_plugin(settings).tick(), board, task_id)
    assert qid and board.asked(task_id)
    return board, task_id, qid


def test_the_command_name_survives_a_real_plugin_context(hb_env):
    import heartbeat
    from hermes_cli.plugins import PluginManager
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    manager = PluginManager()
    heartbeat.register(PluginContext(PluginManifest(name="heartbeat"), manager))

    assert "kanban-ask" in manager._plugin_commands


def test_a_token_in_the_answer_reaches_neither_the_comment_nor_the_journal(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin)

    out, _ctx = command("%s answer use %s" % (qid, TOKEN))

    assert "answered" in out and not board.asked(task_id)
    assert not any(TOKEN in c for c in board.comments(task_id))
    assert not any(TOKEN in reason for _a, reason in journal(hb_env, task_id))


def _ask_directly(env, board, task_id, text):
    from heartbeat import questions

    questions.ask(board.conn, board.task(task_id), text, _tick(env))
    held = [r for r in rows(env) if r[2] == task_id and r[5] == 1]
    assert len(held) == 1, "no open question for %s" % task_id
    return held[0][0]


def test_a_review_phase_question_is_stored_and_answered_by_qid(hb_env):
    board = Board(hb_env)
    task_id = board.review("long review")
    qid = _ask_directly(hb_env, board, task_id, "long review: approve the change?")

    out, _ctx = command("%s answer ship it" % qid)

    assert "answered" in out and rows(hb_env)[0][5] == 0
    assert board.task(task_id).status == "review" and any("ship it" in c for c in board.comments(task_id))


def test_a_todo_phase_question_is_stored_and_answered_by_qid(hb_env):
    board = Board(hb_env)
    parent = board.create("parent", None)
    task_id = kb().create_task(board.conn, title="unassigned child", parents=[parent])
    assert board.task(task_id).status == "todo"
    qid = _ask_directly(hb_env, board, task_id, "unassigned child: who takes it?")

    out, _ctx = command("%s answer coder" % qid)

    assert "answered" in out and rows(hb_env)[0][5] == 0 and board.task(task_id).status == "todo"


def test_a_re_ask_after_an_answer_stays_open_in_triage_and_is_delivered(hb_env, load_plugin):
    from heartbeat import questions

    board, task_id, qid = _asked(hb_env, load_plugin)
    command("%s answer v2" % qid)
    tick = _tick(hb_env)

    questions.ask(board.conn, board.task(task_id), "waiting card: still stuck", tick)
    questions.adopt(board.conn, "default", tick)

    new = [r for r in rows(hb_env) if r[0] != qid]
    assert board.task(task_id).status == "triage" and len(new) == 1 and new[0][5] == 1
    assert any(line.endswith("/kanban-ask %s" % new[0][0]) for line in questions.deliver(tick))


def test_approve_on_a_reassign_question_asks_for_the_target(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin, {"policy": {"stranded_in_ready": "reassign_other"}})
    board.create("reviewer's other card", "reviewer")

    out, ctx = command(qid, "approve", "reviewer")

    assert board.task(task_id).assignee == "reviewer" and "answered" in out
    assert "reviewer" in ctx.asked[1][1] and rows(hb_env)[0][5] == 0


def test_reassign_to_the_same_profile_in_other_case_is_not_carried_out(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin)

    out, _ctx = command("%s reassign Coder" % qid)

    assert "not carried out" in out and board.task(task_id).assignee == "coder"
    assert board.asked(task_id) and rows(hb_env)[0][5] == 1


def test_a_named_profile_session_finds_the_question_the_tick_wrote(hb_env, load_plugin, monkeypatch):
    _board, _task_id, qid = _asked(hb_env, load_plugin)
    (hb_env.hermes_home / "config.yaml").write_text("{}\n")
    profile = hb_env.hermes_home / "profiles" / "x"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))

    out, ctx = command(qid)

    assert len(ctx.asked) == 1 and "no open question" not in out


def test_a_changed_add_comment_refuses_the_answer_and_keeps_the_question(hb_env, load_plugin, monkeypatch):
    board, task_id, qid = _asked(hb_env, load_plugin)
    monkeypatch.setattr(kb(), "add_comment", lambda conn, task_id: None)

    out, _ctx = command("%s answer v2" % qid)

    assert "stock contract changed (contract probe)" in out
    assert board.asked(task_id) and rows(hb_env)[0][5] == 1


def test_a_review_question_goes_stale_after_reopen_and_a_new_review_request(hb_env):
    from heartbeat import questions

    board, k = Board(hb_env), kb()
    task_id = board.review("versioned review")
    qid = _ask_directly(hb_env, board, task_id, "versioned review: approve v1?")
    assert k.reopen_review_task(board.conn, task_id)
    assert k.request_review(board.conn, task_id, summary="v2", force=True)

    questions.adopt(board.conn, "default", _tick(hb_env))

    assert [(r[0], r[5]) for r in rows(hb_env)] == [(qid, 0)]


def test_an_answered_long_review_question_is_not_asked_again_on_the_next_tick(hb_env, load_plugin):
    board = Board(hb_env)
    hb_env.clock.at(0, 11)
    task_id = board.review("slow review")
    hb_env.clock.at(1, 12)
    qid = qid_of(load_plugin().tick(), board, task_id)
    assert qid
    out, _ctx = command("%s answer keep waiting" % qid)
    assert "answered" in out

    hb_env.clock.at(1, 12, 10)
    again = load_plugin().tick()

    assert qid_of(again, board, task_id) is None and [r[0] for r in rows(hb_env)] == [qid]
    assert "ask_held" in [a for a, _r in journal(hb_env, task_id)]


def test_an_unverified_running_worker_is_asked_without_a_block_and_keeps_its_claim(hb_env):
    from heartbeat import questions

    board = Board(hb_env)
    task_id = board.claimed("orphan worker")
    board.conn.execute("UPDATE tasks SET worker_pid = 999999, worker_started_at = 'unverified' WHERE id = ?",
                       (task_id,))

    questions.ask(board.conn, board.task(task_id), "orphan worker: which branch?", _tick(hb_env))

    status, pid, lock = board.conn.execute("SELECT status, worker_pid, claim_lock FROM tasks WHERE id = ?",
                                           (task_id,)).fetchone()
    assert (status, pid) == ("running", 999999) and lock
    assert [(r[2], r[5]) for r in rows(hb_env)] == [(task_id, 1)]


def test_a_disabled_reclaim_asks_without_a_block_and_raises_nothing(hb_env, monkeypatch):
    from heartbeat import questions

    board, k = Board(hb_env), kb()
    task_id = board.claimed("changed reclaim")
    monkeypatch.setattr(k, "reclaim_task", lambda conn, tid: True)  # the probed signature change

    questions.ask(board.conn, board.task(task_id), "changed reclaim: which branch?",
                  _tick(hb_env, disabled={"reclaim", "nudge", "continue"}))

    assert board.task(task_id).status == "running"
    assert [(r[2], r[5]) for r in rows(hb_env)] == [(task_id, 1)]


def test_the_command_registers_an_args_hint_for_the_qid(hb_env):
    import heartbeat
    from hermes_cli.plugins import PluginManager
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    manager = PluginManager()
    heartbeat.register(PluginContext(PluginManifest(name="heartbeat"), manager))

    assert "qid" in str(manager._plugin_commands["kanban-ask"].get("args_hint", ""))


def test_reassign_from_a_legacy_capitalised_assignee_to_the_same_profile_is_not_carried_out(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin)
    board.conn.execute("UPDATE tasks SET assignee = 'Coder' WHERE id = ?", (task_id,))

    out, _ctx = command("%s reassign coder" % qid)

    assert "not carried out" in out and board.task(task_id).assignee == "Coder"
    assert rows(hb_env)[0][5] == 1


def test_approve_with_free_text_on_a_reassign_question_picks_the_target(hb_env, load_plugin):
    board, task_id, qid = _asked(hb_env, load_plugin, {"policy": {"stranded_in_ready": "reassign_other"}})
    board.create("reviewer's other card", "reviewer")

    out, ctx = command("%s approve looks good" % qid, "reviewer")

    assert board.task(task_id).assignee == "reviewer" and "answered" in out
    assert ctx.asked and "reviewer" in ctx.asked[-1][1] and "looks" not in board.task(task_id).assignee


def test_the_stale_question_reply_is_masked(hb_env, load_plugin):
    from kh_ask_fakes import Ctx

    board, task_id, qid = _asked(hb_env, load_plugin)
    kb().unblock_task(board.conn, task_id)
    seen = []

    class Recording(Ctx):
        def redact_text(self, text, *, force=False):
            seen.append(text)
            return super().redact_text(text, force=force)

    import heartbeat

    ctx = Recording()
    heartbeat.register(ctx)
    out = ctx.commands["kanban-ask"]("%s answer late" % qid)

    assert "is closed" in out and out in seen
