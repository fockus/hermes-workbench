"""Contract checks: autonomy limits, the [heartbeat] comment and the fingerprint re-check
(REQ-005, REQ-006, REQ-007, REQ-013, REQ-018)."""

from __future__ import annotations

from kh_contract_board import HB, STALE, Board, question_lines, start
from kh_contract_harness import require, violated


def check_req_005(load, env, monkeypatch) -> None:
    req = "REQ-005"
    board = Board(env)
    env.clock.at(0, 11)
    archive = board.create("archive candidate")
    env.clock.at(0, 11, 50)
    cancel = board.cycling("cancel candidate")
    env.clock.at(0, 12)
    out = start(load, monkeypatch, {"policy": {"stranded_in_ready": "archive", "block_unblock_cycling": "cancel"}}).tick()
    for name, task_id in (("archive", archive), ("cancel", cancel)):
        status = board.task(task_id).status
        require(req, status not in ("archived", "done"), "the %s row was carried out without approval (%s)" % (name, status))
        require(req, question_lines(out, board, task_id), "the %s row is not turned into an approval question" % name)


def check_req_006(load, env, monkeypatch) -> None:
    req = "REQ-006"
    board = Board(env)
    env.clock.at(0, 11)
    tasks = {"complete row": board.create("complete candidate"), "review": board.review("long review"),
             "needs_input": board.needs_input("owner question", "which branch should I rebase on?")}
    s = start(load, monkeypatch, {"policy": {"stranded_in_ready": "complete"}})
    for day, hour in ((0, 12), (1, 12), (1, 13)):
        env.clock.at(day, hour)
        s.tick()
        for name, task_id in tasks.items():
            require(req, board.task(task_id).status != "done", "the %s task was moved to done" % name)
        require(req, board.asked(tasks["needs_input"]), "the tick lifted a needs_input block (status %s)"
                % board.task(tasks["needs_input"]).status)


def check_req_007(load, env, monkeypatch) -> None:
    req = "REQ-007"
    board = Board(env)
    task_id = board.dead("flaky executor")
    s = start(load, monkeypatch)
    automatic = 0
    for death in range(1, 5):
        env.clock.advance(STALE)
        s.tick()
        if board.asked(task_id):
            break
        task = board.task(task_id)
        if task.status == "running":
            violated(req, "death %d of the executor got neither an automatic action nor a question" % death)
        automatic += 1
        board.reclaim_by_dispatcher(task_id)
    require(req, board.asked(task_id), "after %d automatic actions within 24 h the task is still fixed automatically"
            % automatic)
    require(req, automatic <= 3, "%d automatic actions within 24 h before the human question" % automatic)


def check_req_013(load, env, monkeypatch) -> None:
    req = "REQ-013"
    board = Board(env)
    env.clock.at(0, 9)
    dead = board.dead("dead executor")
    env.clock.at(0, 11)
    asked = board.create("needs a human")
    env.clock.at(0, 11, 50)
    looping = board.cycling("looping run")
    env.clock.at(0, 12)
    s = start(load, monkeypatch, {"policy": {"stranded_in_ready": "ask_human"}})
    s.tick()
    for name, task_id in (("reclaimed", dead), ("stopped", looping), ("asked", asked)):
        bodies = board.hb_comments(task_id)
        require(req, any(HB.match(b) for b in bodies),
                "the %s task has no `[heartbeat] <action> — <reason>; next: <step>` comment: %r" % (name, bodies))
    require(req, s.journal_rows(env) >= 3, "the journal holds fewer rows than the actions taken")


def check_req_018(load, env, monkeypatch) -> None:
    req = "REQ-018"
    import hermes_cli.kanban_diagnostics as kd

    board = Board(env)
    env.clock.at(0, 9)
    edited, control = board.dead("edited by a human"), board.dead("left alone")
    env.clock.at(0, 12)
    real, seen = kd.compute_task_diagnostics, []

    def detect_then_edit(task, *args, **kwargs):
        result = real(task, *args, **kwargs)
        if getattr(task, "id", None) == edited and not seen:
            seen.append(task.id)
            board.human_comment(edited, "I am restarting this myself")
        return result

    monkeypatch.setattr(kd, "compute_task_diagnostics", detect_then_edit)
    start(load, monkeypatch).tick()
    require(req, seen, "the tick does not detect through the stock compute_task_diagnostics")
    task = board.task(control)
    require(req, task.status != "running", "the tick acts on no dead executor, so a dropped action cannot be told apart")
    task = board.task(edited)
    require(req, task.status == "running" and task.claim_lock, "the action on a task edited after detection was "
            "not dropped (status %s)" % task.status)
