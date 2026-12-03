"""The phase 1 scenarios of kanban-heartbeat (requirements.md § Scenarios 1-3), line by line, over a world
``make(settings)`` that has ``tick() -> lines``, ``ask(raw, *answers) -> reply``, ``asked`` (the ``ask_choice``
calls) and ``journal(task_id)``: the integration world (Task 8) and the stock-loader world (Task 9) run the same
bodies. External boundaries only: the frozen clock, a dead worker pid, the stock diagnostics hook of the edit."""

from kh_contract_board import STALE, Board, LockHolder, kb
from kh_contract_harness import model_modules
from kh_fakes import forget_model_clients
from kh_int_world import qid, questions, worker_gone



def _returned(board, task_id):
    task = board.task(task_id)
    return task.status == "ready" and task.claim_lock is None


def req_001(hb_env, monkeypatch, make):
    # GIVEN a running task whose worker process is gone, a ready task without an assignee for two hours and a
    # team-board task whose claim expired
    board = Board(hb_env)
    dead = board.dead("dead executor")
    worker_gone(board, dead)
    unassigned = board.create("nobody's", assignee=None)
    team = board.claimed("team card", assignee="team-0a1b2c", ttl=300)
    hb_env.clock.advance(STALE)
    world = make({"policy": {"unassigned": "assign", "stranded_in_ready": None}})
    forget_model_clients(monkeypatch)

    # WHEN the heartbeat cron fires
    world.tick()

    # THEN the dead executor's task is reclaimed and the expired claim returned, with no model call
    assert _returned(board, dead) and _returned(board, team)
    assert model_modules() == []
    # (the unassigned one assigned within its role: req_001_assign, the role is its parent's assignee)
    # AND each task carries a [heartbeat] comment with action, reason and next step; the journal holds the three
    for task_id, action in ((dead, "reclaim"), (team, "reclaim")):
        (comment,) = board.hb_comments(task_id)
        assert comment.startswith("[heartbeat] %s — " % action) and "; next: " in comment
        assert [a for _t, a, _r, _s in world.journal(task_id)] == [action]
    # AND a second cron firing while the first tick still holds the lock is skipped
    before = [board.snapshot(t) for t in (dead, unassigned, team)]
    hb_env.clock.advance(STALE)
    holder = LockHolder(hb_env.state / "tick.lock")
    try:
        lines = world.tick()
    finally:
        holder.release()
    assert lines == ["skipped: the previous heartbeat tick is still running"]
    assert [board.snapshot(t) for t in (dead, unassigned, team)] == before and len(world.journal()) == 3


def req_001_assign(hb_env, make):
    # GIVEN a task without an assignee for two hours whose parent card is assigned to the coder profile (AGR-072)
    coder = hb_env.hermes_home / "profiles" / "coder"
    coder.mkdir(parents=True)
    (coder / "config.yaml").write_text("{}\n", encoding="utf-8")
    board = Board(hb_env)
    unassigned = board.create("nobody's", assignee=None)
    kb().link_tasks(board.conn, board.create("parent card", assignee="coder"), unassigned)
    hb_env.clock.advance(STALE)
    world = make({"policy": {"unassigned": "assign", "stranded_in_ready": None}})

    # WHEN the heartbeat cron fires
    world.tick()

    # THEN the tick assigns the unassigned one within its role, with no question
    assert board.task(unassigned).assignee == "coder" and not board.asked(unassigned)
    assert [a for _t, a, _r, _s in world.journal(unassigned)] == ["assign"]
    (comment,) = board.hb_comments(unassigned)
    assert comment.startswith("[heartbeat] assign — ") and "; next: " in comment


def req_005(hb_env, monkeypatch, make):
    import hermes_cli.kanban_diagnostics as kd

    # GIVEN a policy row that maps a finding to archive and a task that already received three automatic
    # actions today
    world = make({"policy": {"stranded_in_ready": "archive", "stale_running": "reclaim",
                                      "claim_expired": "reclaim"}})
    board = Board(hb_env)
    tired = board.dead("tired executor")
    for _death in range(3):
        hb_env.clock.advance(STALE)
        world.tick()
        assert _returned(board, tired)
        board.reclaim_by_dispatcher(tired)
    archive, edited = board.create("archive candidate"), board.dead("edited by a human")
    owner = board.needs_input("owner question", "which branch should I rebase on?")
    hb_env.clock.advance(STALE)
    # ... and a task a human edits after detection
    real, seen = kd.compute_task_diagnostics, []

    def detect_then_edit(task, *args, **kwargs):
        found = real(task, *args, **kwargs)
        if task.id == edited and not seen:
            seen.append(board.human_comment(edited, "I am restarting this myself"))
        return found

    monkeypatch.setattr(kd, "compute_task_diagnostics", detect_then_edit)

    # WHEN the tick processes them
    lines = world.tick()

    # THEN archive becomes an approval question instead of an action
    assert board.task(archive).status != "archived" and questions(lines, archive)
    assert "approval needed to archive" in world.journal(archive)[-1][2]
    # the over-limit task gets only a human question
    assert board.asked(tired) and [a for _t, a, _r, _s in world.journal(tired)] == ["reclaim"] * 3 + ["ask_human"]
    # and the edited task's action is dropped
    assert seen and board.task(edited).status == "running"
    assert [a for _t, a, _r, _s in world.journal(edited)] == ["drop"]
    # AND no task is ever moved to done and no needs_input block is lifted by the tick
    assert all(t.status != "done" for t in kb().list_tasks(board.conn))
    assert board.asked(owner)


def req_009(hb_env, make):
    # GIVEN a block_unblock_cycling task, a task blocked with needs_input by the compaction-quality watchdog and
    # quiet hours from 23:00 to 09:00
    world = make({"policy": {"block_unblock_cycling": "ask_human"},
                           "quiet_hours": {"start": "23:00", "end": "09:00"}})
    board = Board(hb_env)
    hb_env.clock.at(0, 23, 5)
    watchdog = board.needs_input("watchdog stop", "compaction-quality watchdog: no progress in 3 turns — continue?")
    looping = board.cycling("looping run")

    # WHEN ticks run at 23:30 and 09:00
    hb_env.clock.at(0, 23, 30)
    night = world.tick()
    hb_env.clock.at(1, 9)
    morning = world.tick()

    # THEN nothing is sent at 23:30
    assert night == [] and board.asked(looping)
    # one morning digest at 09:00 lists both questions with answer, approve, reassign, cancel and later choices
    assert morning[0] == "[heartbeat] digest: 2 question(s) held over quiet hours" and len(morning) == 3
    qids = {task_id: qid(morning, task_id) for task_id in (looping, watchdog)}
    for task_id, q in qids.items():
        assert world.ask(q).startswith("usage: /kanban-ask %s" % q)
        assert world.asked[-1][1] == ["answer", "approve", "reassign", "cancel", "later"]
    # and the 09:00 question unanswered for 24 hours gets one reminder instead of a new question
    hb_env.clock.at(1, 12)
    assert world.tick() == []
    hb_env.clock.at(2, 9)
    reminders = world.tick()
    assert sorted(reminders) == sorted(x for x in reminders if x.startswith("[heartbeat] reminder")) and len(reminders) == 2
    assert {task_id: qid(reminders, task_id) for task_id in qids} == qids
    hb_env.clock.at(2, 9, 10)
    assert world.tick() == []

    # AND choosing reassign through the heartbeat command comments the answer, lifts needs_input and reassigns
    reply = world.ask("%s reassign reviewer" % qids[looping])
    assert "answered (reassign)" in reply
    assert any("reassign to reviewer" in c for c in board.hb_comments(looping))
    task = board.task(looping)
    assert not board.asked(looping) and task.assignee == "reviewer"
