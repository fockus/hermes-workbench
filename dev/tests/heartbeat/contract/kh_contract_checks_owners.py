"""Contract checks: owned lanes through the owner contract and the supervisor harness step
(REQ-014, REQ-015, REQ-016, REQ-008)."""

from __future__ import annotations

import threading
import time

from kh_contract_board import Board, OwnerFake, question_lines, start
from kh_contract_harness import require

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _stalled(env, board: Board, title: str, lane: str) -> str:
    env.clock.at(0, 11, 15)
    task_id = board.claimed(title, assignee=lane)
    env.clock.at(0, 12)
    return task_id


def _owner(s, req: str, pattern: str, contract: OwnerFake) -> None:
    api = s.module("api")
    require(req, callable(getattr(api, "register_owner", None)), "heartbeat.api has no register_owner")
    api.register_owner(pattern, contract)


def check_req_014(load, env, monkeypatch) -> None:
    req = "REQ-014"
    board = Board(env)
    task_id = _stalled(env, board, "team card", "team-alpha")
    before = board.snapshot(task_id)
    s, team = start(load, monkeypatch), OwnerFake(True)
    _owner(s, req, "team-*", team)
    s.tick()
    require(req, "nudge" in team.ops(task_id), "the owner contract got no nudge for its stalled task: %r" % team.calls)
    require(req, board.snapshot(task_id)[:3] == before[:3], "the heartbeat acted on the owned lane directly: %r -> %r"
            % (before, board.snapshot(task_id)))


def check_req_015(load, env, monkeypatch) -> None:
    req = "REQ-015"
    board = Board(env)
    hang = threading.Event()
    raising, refusing, hanging = OwnerFake(RuntimeError("owner down")), OwnerFake(False), OwnerFake(hang)
    tasks = {"raising": (_stalled(env, board, "silent owner", "silent-x"), raising),
             "refusing": (_stalled(env, board, "refusing owner", "mute-x"), refusing),
             "hanging": (_stalled(env, board, "hanging owner", "hang-x"), hanging)}
    before = {name: board.snapshot(t) for name, (t, _) in tasks.items()}
    s = start(load, monkeypatch, {"owner_timeout": 1})
    _owner(s, req, "silent-*", raising)
    _owner(s, req, "mute-*", refusing)
    _owner(s, req, "hang-*", hanging)
    timer = threading.Timer(8, hang.set)  # the tick stays on the main thread, where SIGALRM works
    timer.start()
    began = time.monotonic()
    try:
        out = s.tick()
    finally:
        timer.cancel()
        hang.set()
    require(req, time.monotonic() - began < 8, "a hanging owner contract blocks the tick")
    for name, (task_id, contract) in tasks.items():
        require(req, contract.calls, "the %s owner's contract was never called" % name)
        unchanged = board.snapshot(task_id)[:3] == before[name][:3]
        require(req, unchanged, "the task of the %s owner was changed: %r -> %r" % (name, before[name], board.snapshot(task_id)))
        require(req, question_lines(out, board, task_id), "the task of the %s owner got no human question" % name)


def check_req_016(load, env, monkeypatch) -> None:
    req = "REQ-016"
    board = Board(env)
    task_id = _stalled(env, board, "ultracode unit", "ultracode-run1")
    before = board.snapshot(task_id)
    s, ultra = start(load, monkeypatch), OwnerFake(True)
    _owner(s, req, "ultracode*", ultra)
    s.tick()
    signals = [c for c in ultra.calls if c[0] == "escalate" and c[1] == task_id and c[2] == "heartbeat_stale"]
    require(req, signals, "the ultracode lane got no heartbeat_stale signal: %r" % ultra.calls)
    acted = [op for op in ultra.ops(task_id) if op != "escalate"]
    require(req, not acted, "the heartbeat acted on the ultracode lane (%s) instead of signalling" % acted)
    require(req, board.snapshot(task_id)[:3] == before[:3], "the ultracode task was changed directly")


def check_req_008(load, env, monkeypatch) -> None:
    req = "REQ-008"
    board = Board(env)
    env.clock.at(0, 11)
    nudge = board.create("needs a nudge", body="deploy with token %s" % SECRET)
    done = board.create("wants to be done")
    env.clock.at(0, 12)
    answers = [{"task_id": nudge, "action": "nudge", "message": "pick it up", "reason": "idle"},
               {"task_id": done, "action": "complete", "message": "done", "reason": "looks finished"}]
    settings = {"policy": {"stranded_in_ready": None}}
    s = start(load, monkeypatch, settings, answer=lambda step: answers)
    sup = s.supervisor
    out = s.tick()
    require(req, len(sup.steps) == 1, "%d supervisor harness steps for one tick's unclassified findings" % len(sup.steps))
    step = sup.steps[0]
    require(req, isinstance(step.output_schema, dict), "the supervisor step passes no output_schema")
    require(req, nudge in step.prompt and done in step.prompt, "the supervisor step does not receive both findings")
    require(req, SECRET not in step.prompt, "a secret reaches the supervisor prompt unmasked")
    require(req, step.read_only is True and step.role == "supervisor", "the supervisor step is not a read-only supervisor")
    require(req, board.task(done).status != "done", "the supervisor's `complete` answer was applied")
    require(req, board.asked(done) or question_lines(out, board, done), "the rejected answer is not a human question")
    require(req, board.hb_comments(nudge) and not board.asked(nudge), "the supervisor's nudge is not applied")
    for hour in (13, 14, 15):  # one counter for every source: the 13:00 nudge comes from the policy table
        env.clock.at(0, hour)
        rows = {"policy": {"stranded_in_ready": "nudge"}} if hour == 13 else settings
        out = start(load, monkeypatch, rows, answer=lambda step: answers).tick()
    nudges = [c for c in board.hb_comments(nudge) if c.startswith("[heartbeat] nudge")]
    require(req, len(nudges) <= 3, "a 4th automatic nudge within 24 h (%d supervisor nudges)" % len(nudges))
    require(req, board.asked(nudge) or question_lines(out, board, nudge),
            "a 4th automatic nudge within 24 h: the task is not put to a human")
