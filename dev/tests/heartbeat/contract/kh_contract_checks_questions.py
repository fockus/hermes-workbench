"""Contract checks: the single human-question channel - needs_input, quiet hours, one reminder,
answers through /kanban-ask (REQ-009, REQ-010, REQ-011, REQ-012, REQ-017)."""

from __future__ import annotations

from kh_contract_board import Board, kb, qid_of, question_lines, start
from kh_contract_checks_owners import SECRET
from kh_contract_harness import require

ASK = {"policy": {"stranded_in_ready": "ask_human"}}


def _values(choices: list) -> str:
    return " ".join(str(c.get("value", "")) + " " + str(c.get("label", "")) if isinstance(c, dict) else str(c)
                    for c in choices).lower()


def check_req_009(load, env, monkeypatch) -> None:
    req = "REQ-009"
    board = Board(env)
    env.clock.at(0, 11)
    task_id = board.create("whom to ask")
    env.clock.at(0, 12)
    out = start(load, monkeypatch, ASK).tick()
    require(req, board.asked(task_id), "the task needing a human is not blocked with needs_input")
    reasons = [e.payload.get("reason") for e in kb().list_events(board.conn, task_id)
               if e.kind == "blocked" and isinstance(e.payload, dict)]
    require(req, any(reasons), "the needs_input block carries no question")
    lines = question_lines(out, board, task_id)
    require(req, len(lines) == 1, "%d question lines for one task: %r" % (len(lines), out[-400:]))
    qid = qid_of(out, board, task_id)
    require(req, qid, "the question line names no `/kanban-ask <qid>`")
    s = start(load, monkeypatch, ASK)  # /kanban-ask runs in the gateway, not in the tick's process
    s.command(qid, "later")
    require(req, len(s.ctx.asked) == 1, "`/kanban-ask %s` asked %d questions" % (qid, len(s.ctx.asked)))
    offered = _values(s.ctx.asked[0][1])
    missing = [c for c in ("answer", "approve", "reassign", "cancel", "later") if c not in offered]
    require(req, not missing, "the question offers no %s choice" % ", ".join(missing))


def check_req_010(load, env, monkeypatch) -> None:
    req = "REQ-010"
    board = Board(env)
    env.clock.at(0, 21)
    stranded = board.create("night question")
    env.clock.at(0, 22, 50)
    watchdog = board.needs_input("watchdog night", "compaction-quality watchdog: summary dropped the plan — continue?")
    for day, hour, minute in ((0, 23, 30), (1, 2, 0)):
        env.clock.at(day, hour, minute)
        out = start(load, monkeypatch, ASK).tick()
        for task_id in (stranded, watchdog):
            require(req, not question_lines(out, board, task_id), "a question is sent at %02d:%02d in quiet hours"
                    % (hour, minute))
    env.clock.at(1, 9, 5)
    digest = start(load, monkeypatch, ASK).tick()
    for task_id in (stranded, watchdog):
        require(req, question_lines(digest, board, task_id), "the morning digest misses a held question")
    env.clock.at(1, 9, 15)
    again = start(load, monkeypatch, ASK).tick()
    require(req, not any(question_lines(again, board, t) for t in (stranded, watchdog)),
            "held questions are sent again after the morning digest")


def check_req_011(load, env, monkeypatch) -> None:
    req = "REQ-011"
    board = Board(env)
    env.clock.at(0, 11)
    task_id = board.create("unanswered")
    seen = {}
    for day, hour, minute in ((0, 12, 0), (0, 12, 10), (1, 12, 5), (1, 12, 15), (1, 18, 0), (2, 12, 10)):
        env.clock.at(day, hour, minute)
        out = start(load, monkeypatch, ASK).tick()
        seen[(day, hour, minute)] = (len(question_lines(out, board, task_id)), qid_of(out, board, task_id))
    first = seen[(0, 12, 0)][1]
    require(req, first, "the question is never sent")
    require(req, seen[(0, 12, 10)][0] == 0, "the question is repeated before 24 h")
    count, qid = seen[(1, 12, 5)]
    require(req, count == 1, "%d lines after 24 h unanswered instead of one reminder" % count)
    require(req, qid == first, "after 24 h a new question %s replaced the reminder of %s" % (qid, first))
    require(req, seen[(1, 12, 15)][0] == 0 and seen[(1, 18, 0)][0] == 0 and seen[(2, 12, 10)][0] == 0,
            "more than one reminder is sent")


def check_req_012(load, env, monkeypatch) -> None:
    req = "REQ-012"
    board = Board(env)
    env.clock.at(0, 11)
    archive = board.create("archive candidate")
    owner = board.needs_input("owner asks", "which database should I migrate?")
    env.clock.at(0, 12)
    settings = {"policy": {"stranded_in_ready": "archive"}}
    out = start(load, monkeypatch, settings).tick()
    q_archive, q_owner = qid_of(out, board, archive), qid_of(out, board, owner)
    require(req, q_archive and q_owner, "the questions are not delivered with a `/kanban-ask <qid>`")
    start(load, monkeypatch, settings).command(q_archive, "approve")
    require(req, any("approve" in c.lower() for c in board.comments(archive)), "the approval is not a task comment")
    require(req, board.task(archive).status == "archived", "the approved archive is not carried out (%s)"
            % board.task(archive).status)
    start(load, monkeypatch, settings).command("%s answer use the staging database" % q_owner)
    require(req, any("use the staging database" in c for c in board.comments(owner)), "the answer is not a task comment")
    require(req, not board.asked(owner), "the answer does not lift the needs_input block")


def check_req_017(load, env, monkeypatch) -> None:
    req = "REQ-017"
    main, second = Board(env), Board(env, "second")
    env.clock.at(0, 11)
    ultra = main.needs_input("unit split", "ADaPT: split the unit or continue?", assignee="ultracode-run1")
    team = second.needs_input("api version", "teammate bob: which API version? token %s" % SECRET,
                              assignee="team-alpha")
    env.clock.at(0, 12)
    out = start(load, monkeypatch).tick()
    for board, task_id in ((main, ultra), (second, team)):
        lines = question_lines(out, board, task_id)
        require(req, len(lines) == 1, "an owner's needs_input on lane %s is delivered %d times"
                % (board.task(task_id).assignee, len(lines)))
    require(req, "which API version" in question_lines(out, second, team)[0], "the delivered question drops its text")
    require(req, SECRET not in out, "a secret in the owner's question is delivered unmasked")
    env.clock.at(0, 12, 10)
    require(req, not question_lines(start(load, monkeypatch).tick(), second, team), "an owner's question is delivered again")
    qid = qid_of(out, second, team)
    s = start(load, monkeypatch)
    s.command(qid, "later")
    require(req, s.ctx.asked and "which API version" in s.ctx.asked[-1][0] and SECRET not in s.ctx.asked[-1][0],
            "`/kanban-ask %s` asks without the question text or with the secret unmasked: %r" % (qid, s.ctx.asked[-1:]))
    start(load, monkeypatch).command("%s answer v2" % qid)
    require(req, any("v2" in c for c in second.comments(team)) and not second.asked(team),
            "the answer does not return to the owner's task as a comment with needs_input lifted")
