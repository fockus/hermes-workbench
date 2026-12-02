"""kanban-heartbeat Task 4: the policy table and the single executor with the stock actions (REQ-003…007,
REQ-013, REQ-018, NFR-003). Boards are built with stock ``kanban_db`` calls on a temporary HERMES_HOME with a
frozen clock; the question port and the messenger are recorded, never real."""

import pytest
from kh_contract_board import HB, STALE, Board, kb
from kh_fakes import Asked, _finding, _journal, _run_tick, _tick

MIN = 60


class Messenger:
    def __init__(self, answer=True):
        self.answer, self.calls = answer, []

    def nudge(self, task, text):
        self.calls.append(("nudge", task.id, text))
        return self.answer

    def continue_(self, task):
        self.calls.append(("continue", task.id))
        return self.answer


def test_tick_default_ports_are_the_policy_route_and_the_executor():
    from heartbeat import act, policy, tick

    assert tick.Ports().route is policy.route
    assert tick.Ports().act is act.act


def test_dead_executor_reclaim_then_reassign_then_question_never_a_fourth_auto_action(hb_env):
    from heartbeat import act

    board, asked = Board(hb_env), Asked()
    task_id = board.dead("flaky executor")
    actions = []
    for _death in range(4):
        hb_env.clock.advance(STALE)
        _run_tick(hb_env, executor=act.Executor(ask=asked))
        actions.append([a for t, a, _r, _s in _journal(hb_env) if t == task_id][-1])
        if board.task(task_id).status != "running":
            board.reclaim_by_dispatcher(task_id)

    assert actions == ["reclaim", "reassign_same_role", "ask_human", "ask_human"]
    assert board.task(task_id).assignee == "coder"
    assert [t for t, _q in asked.calls] == [task_id, task_id]
    assert _tick(hb_env).store.actions_since("default", task_id) == 2


def test_policy_fourth_auto_action_within_a_day_becomes_a_human_question(hb_env):
    from heartbeat import policy

    board = Board(hb_env)
    task_id = board.claimed("silent run")
    hb_env.clock.advance(31 * MIN)
    finding = _finding(hb_env, board, task_id, "no_progress")

    rows = {"no_progress": "nudge"}
    third, fourth = policy.decide(finding, 2, rows), policy.decide(finding, 3, rows)

    assert (third.action, third.klass) == ("nudge", "auto")
    assert (fourth.action, fourth.klass) == ("ask_human", "human")


def test_archive_row_becomes_an_approval_question_and_the_task_is_not_archived(hb_env):
    from heartbeat import act

    board, asked = Board(hb_env), Asked()
    task_id = board.create("archive candidate")
    hb_env.clock.advance(40 * MIN)

    _run_tick(hb_env, {"policy": {"stranded_in_ready": "archive"}}, act.Executor(ask=asked))

    assert board.task(task_id).status == "ready"
    assert len(asked.calls) == 1 and asked.calls[0][0] == task_id and "archive" in asked.calls[0][1]
    assert [a for t, a, _r, _s in _journal(hb_env) if t == task_id] == ["ask_human"]


@pytest.mark.parametrize("source", ["table", "supervisor", "owner", "user"])
def test_complete_and_needs_input_lift_are_refused_from_every_source(hb_env, source):
    from heartbeat import act, policy

    board, asked = Board(hb_env), Asked()
    running = board.claimed("silent run")
    waiting = board.needs_input("owner question", "which branch?")
    hb_env.clock.advance(25 * 3600)
    executor, stalled = act.Executor(ask=asked), _finding(hb_env, board, running, "no_progress")
    for finding, action in ((stalled, "complete"), (_finding(hb_env, board, waiting, "needs_input"), "unblock")):
        decision = policy.Decision(finding, action, "auto", "proposed by %s" % source, source)

        executor.apply(board.conn, decision, _tick(hb_env))

    assert board.task(running).status == "running"
    assert (board.task(waiting).status, board.task(waiting).block_kind) == ("blocked", "needs_input")
    rows = _journal(hb_env)
    assert len(rows) == 2 and all(a == "ask_human" and "refused" in r for _t, a, r, _s in rows)
    assert policy.decide(stalled, 0, {"no_progress": "complete"}).action == "ask_human"


def _edit_status(board, task_id):
    kb().block_task(board.conn, task_id, reason="human stop")


def _edit_assignee(board, task_id):
    kb().reassign_task(board.conn, task_id, "reviewer", reclaim_first=True)


def _edit_run(board, task_id):
    kb().reclaim_task(board.conn, task_id)
    board.reclaim_by_dispatcher(task_id)


def _edit_event(board, task_id):
    board.human_comment(task_id, "I am restarting this myself")


@pytest.mark.parametrize("edit", [_edit_status, _edit_assignee, _edit_run, _edit_event])
def test_task_edited_after_detection_is_dropped_with_a_journal_row(hb_env, edit):
    from heartbeat import act, policy

    board = Board(hb_env)
    task_id = board.dead("edited by a human")
    hb_env.clock.advance(STALE)
    decision = policy.decide(_finding(hb_env, board, task_id, "stale_running"), 0)
    edit(board, task_id)
    before = board.snapshot(task_id)

    result = act.Executor().apply(board.conn, decision, _tick(hb_env))

    assert result == "dropped"
    assert board.snapshot(task_id) == before and board.hb_comments(task_id) == []
    assert [(a, s) for _t, a, _r, s in _journal(hb_env)] == [("drop", "table")]
    assert _tick(hb_env).store.actions_since("default", task_id) == 0


def test_every_applied_action_leaves_one_heartbeat_comment_and_one_journal_row(hb_env):
    from heartbeat import act

    board = Board(hb_env)
    hb_env.clock.at(0, 9)
    dead = board.dead("dead executor")
    hb_env.clock.at(0, 11)
    stranded = board.create("stranded")
    hb_env.clock.at(0, 11, 15)
    stalled = board.claimed("stalled run")
    hb_env.clock.at(0, 11, 50)
    looping = board.cycling("looping run")
    hb_env.clock.at(0, 12)

    _run_tick(hb_env, executor=act.Executor(ask=Asked()))

    rows = _journal(hb_env)
    for task_id, action in ((dead, "reclaim"), (stranded, "ask_human"), (stalled, "nudge"), (looping, "stop")):
        (comment,) = board.hb_comments(task_id)
        assert HB.match(comment) and comment.startswith("[heartbeat] %s — " % action)
        assert [a for t, a, _r, _s in rows if t == task_id] == [action]
    assert len(rows) == 4
    assert board.task(dead).status == "ready" and board.task(looping).block_kind == "capability"


def test_profile_worker_nudge_keeps_its_assignee_and_reclaims(hb_env):
    board = Board(hb_env)
    task_id = board.claimed("stalled run")
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env)

    task = board.task(task_id)
    assert (task.status, task.assignee, task.claim_lock) == ("ready", "coder", None)
    (comment,) = board.hb_comments(task_id)
    assert comment.startswith("[heartbeat] nudge — ")


@pytest.mark.parametrize("assignee, kind", [("team-alpha", "subagent"), ("ultracode-codex", "harness")])
def test_run_nudge_with_the_default_messenger_becomes_a_question(hb_env, assignee, kind):
    from heartbeat import act

    board, asked = Board(hb_env), Asked()
    task_id = board.claimed("team card", assignee=assignee)
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env, executor=act.Executor(ask=asked))

    assert board.task(task_id).status == "running"
    assert [t for t, _q in asked.calls] == [task_id]
    ((_t, action, reason, _s),) = _journal(hb_env)
    assert action == "ask_human" and "no messenger for %s run" % kind in reason


def test_run_nudge_goes_through_an_injected_messenger(hb_env):
    from heartbeat import act

    board, messenger = Board(hb_env), Messenger()
    task_id = board.claimed("team card", assignee="team-alpha")
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env, executor=act.Executor(messenger=messenger, ask=Asked()))

    assert [c[:2] for c in messenger.calls] == [("nudge", task_id)]
    assert board.task(task_id).status == "running"
    assert [a for _t, a, _r, _s in _journal(hb_env)] == ["nudge"]


def test_config_row_set_to_none_leaves_its_kind_unclassified_and_untouched(hb_env):
    from heartbeat import policy

    board = Board(hb_env)
    task_id = board.cycling("looping run")
    settings = {"policy": {"block_unblock_cycling": None}}
    finding = _finding(hb_env, board, task_id, "block_unblock_cycling")

    decision = policy.route([finding], _tick(hb_env, settings))[0]
    _run_tick(hb_env, settings)

    assert decision.klass == "unclassified"
    assert board.task(task_id).status == "running" and board.hb_comments(task_id) == []
    assert _journal(hb_env) == []


def test_action_disabled_by_the_probe_is_not_called_and_becomes_a_question(hb_env, monkeypatch):
    from heartbeat import act, policy

    board, asked, called = Board(hb_env), Asked(), []
    task_id = board.dead("dead executor")
    hb_env.clock.advance(STALE)
    decision = policy.decide(_finding(hb_env, board, task_id, "stale_running"), 0)
    monkeypatch.setattr(kb(), "reclaim_task", lambda *a, **k: called.append(a))

    act.Executor(ask=asked).apply(board.conn, decision, _tick(hb_env, disabled={"reclaim"}))

    assert called == [] and board.task(task_id).status == "running"
    assert [t for t, _q in asked.calls] == [task_id]
    ((_t, action, reason, _s),) = _journal(hb_env)
    assert action == "ask_human" and "reclaim" in reason
