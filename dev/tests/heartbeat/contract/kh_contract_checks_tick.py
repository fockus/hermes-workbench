"""Contract checks: the no-model tick, detection, the policy table and the automatic actions
(REQ-001, REQ-002, REQ-019, REQ-003, REQ-004)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from kh_contract_board import STALE, Board, LockHolder, question_lines, start
from kh_contract_harness import model_modules, require, violated


def _recovered(board: Board, task_id: str) -> bool:
    task = board.task(task_id)
    return task.status in ("ready", "todo") and task.claim_lock is None


def _heartbeat_jobs(env) -> list:
    from cron.jobs import list_jobs

    found = []
    for job in list_jobs(include_disabled=True):
        script = str(job.get("script") or "")
        path = Path(script).expanduser()
        path = path if path.is_absolute() else env.hermes_home / "scripts" / script
        text = script + (path.read_text(encoding="utf-8", errors="replace") if script and path.is_file() else "")
        if "heartbeat tick" in text or "heartbeat tick" in json.dumps(job):
            found.append(job)
    return found


def check_req_001(load, env, monkeypatch) -> None:
    req = "REQ-001"
    main, second = Board(env), Board(env, "second")
    on_main, on_second = main.dead("dead on main"), second.dead("dead on second", assignee="reviewer")
    env.clock.advance(STALE)
    for name in model_modules():
        monkeypatch.delitem(sys.modules, name)
        parent, _, child = name.rpartition(".")
        if sys.modules.get(parent) is not None:  # else `from parent import child` reuses the attribute
            monkeypatch.delattr(sys.modules[parent], child, raising=False)
    s = start(load, monkeypatch)
    holder = LockHolder(env.state / "tick.lock")
    began = time.monotonic()
    try:
        out = s.tick()
    finally:
        holder.release()
    waited = time.monotonic() - began
    require(req, waited < 3, "a tick that found tick.lock held does not exit at once (%.1f s)" % waited)
    require(req, "skipped" in out.lower(), "a tick while the previous one holds tick.lock is not skipped: %r" % out[-300:])
    require(req, main.task(on_main).status == "running" and second.task(on_second).status == "running",
            "a tick that found tick.lock held still acted on the boards")
    require(req, not model_modules(), "the plugin or its first tick imported a model client: %s" % model_modules())
    s.tick()
    leaked = model_modules()
    require(req, not leaked, "the tick imported a model client: %s" % leaked)
    require(req, s.supervisor is None or not s.supervisor.steps, "the tick ran a supervisor harness step")
    for board, task_id in ((main, on_main), (second, on_second)):
        require(req, _recovered(board, task_id),
                "the tick did not recover the dead executor's task on board %s" % (board.slug or "default"))
    from cron.jobs import use_cron_store

    with use_cron_store(env.hermes_home):
        s.cli("install")
        s.cli("install")
        jobs = _heartbeat_jobs(env)
    require(req, len(jobs) == 1, "`heartbeat install` twice leaves %d cron jobs running `heartbeat tick`" % len(jobs))
    job, sched = jobs[0], jobs[0].get("schedule") or {}
    require(req, job.get("no_agent") is True, "the heartbeat cron job is not a no_agent script job")
    require(req, job.get("enabled", True) is not False, "the heartbeat cron job is disabled")
    require(req, str(job.get("deliver") or "local").strip() not in ("", "local"),
            "the heartbeat cron job delivers nowhere (deliver %r)" % job.get("deliver"))
    require(req, (sched.get("kind") == "interval" and sched.get("minutes") == 10) or sched.get("expr") == "*/10 * * * *",
            "the heartbeat cron job does not fire every 10 minutes: %r" % sched)


def _touched(board: Board, task_id: str, before: tuple, out: str) -> bool:
    return (board.snapshot(task_id) != before or bool(board.hb_comments(task_id))
            or bool(question_lines(out, board, task_id)))


def check_req_002(load, env, monkeypatch) -> None:
    req = "REQ-002"
    board = Board(env)
    tasks = {"stranded_in_ready": board.create("stranded"), "no progress": board.claimed("silent run"),
             "unassigned": board.create("nobody's", assignee=None), "long review": board.review("waiting review")}
    before = {name: board.snapshot(t) for name, t in tasks.items()}
    s = start(load, monkeypatch)
    plan = ((20 * 60, ()), (40 * 60, ("stranded_in_ready", "no progress")), (70 * 60, ("unassigned",)),
            (24 * 3600 + 600, ("long review",)))
    start_at, due = env.clock.now, set()
    for offset, newly in plan:
        env.clock.now = start_at + offset
        out = s.tick()
        due.update(newly)
        for name, task_id in tasks.items():
            hit = _touched(board, task_id, before[name], out)
            if name in newly:
                require(req, hit, "a %s task is not detected %d min in" % (name, offset // 60))
            elif name not in due:
                require(req, not hit, "a %s task is acted on below its threshold (%d min)" % (name, offset // 60))


def check_req_019(load, env, monkeypatch) -> None:
    req = "REQ-019"
    board = Board(env)
    claim = board.claimed("team card", assignee="team-alpha", ttl=300)
    watchdog = board.needs_input("watchdog stop", "compaction-quality watchdog: no progress in 3 turns — continue?")
    env.clock.advance(15 * 60)
    out = start(load, monkeypatch).tick()
    require(req, _recovered(board, claim), "an expired team-board claim is not returned (status %s)" % board.task(claim).status)
    require(req, question_lines(out, board, watchdog), "the watchdog's needs_input question is not delivered")


def check_req_003(load, env, monkeypatch) -> None:
    req = "REQ-003"
    board = Board(env)
    first = board.create("first")
    env.clock.advance(40 * 60)
    start(load, monkeypatch, {"policy": {"stranded_in_ready": "ask_human"}}).tick()
    require(req, board.asked(first), "the configured row stranded_in_ready -> ask_human is not followed")
    second = board.create("second")
    env.clock.advance(40 * 60)
    start(load, monkeypatch, {"policy": {"stranded_in_ready": "stop"}}).tick()
    kind = board.task(second).block_kind
    if kind != "capability":
        violated(req, "the configured row stranded_in_ready -> stop is not followed (block kind %r)" % kind)


def check_req_004(load, env, monkeypatch) -> None:
    req = "REQ-004"
    board = Board(env)
    env.clock.at(0, 9)
    dead = board.dead("dead executor")
    env.clock.at(0, 11, 15)
    stalled = board.claimed("stalled run")
    env.clock.at(0, 11, 50)
    looping = board.cycling("looping run")
    env.clock.at(0, 12)
    start(load, monkeypatch).tick()
    for name, task_id in (("dead executor", dead), ("stalled run", stalled), ("looping run", looping)):
        require(req, not board.asked(task_id), "the %s is put to a human instead of fixed automatically" % name)
    require(req, _recovered(board, dead), "the dead executor's task is not reclaimed")
    require(req, board.hb_comments(stalled), "the stalled run is not nudged (no [heartbeat] comment)")
    require(req, _recovered(board, stalled),
            "the stalled run is nudged without reclaim_task (status %s)" % board.task(stalled).status)
    require(req, board.task(stalled).assignee == "coder",
            "the stalled run is nudged without keeping its assignee (%r)" % board.task(stalled).assignee)
    require(req, board.task(looping).block_kind == "capability",
            "the looping run is not stopped with a capability block (%r)" % board.task(looping).block_kind)
