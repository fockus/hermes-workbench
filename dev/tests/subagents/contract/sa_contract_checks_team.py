"""Contract checks: team mode (board, claims, gates, idle, commands) and the shared agent API.

Team surface (beyond the spec text): ``subagents.team.create_team(lead_session_id, teammates,
tasks) -> team_id`` (teammates are names of spawned named agents; a task is ``{"title",
"depends_on": [titles], "files": [paths], "verify": shell command}``; a refusal raises),
``claim_next(team_id, teammate) -> kanban task id | None`` and ``request_changes(team_id, task_id,
feedback)``. A teammate finishes through stock ``complete_task``; the gate observes the stock
``kanban_task_completed`` hook. API: ``subagents.api.SubagentsAPI()`` as in design.md.
"""

from __future__ import annotations

import sys
import types

from sa_contract_harness import require, violated, write_agent
from sa_contract_stock import DelegateRecorder, pre_tool_call, spawn, stop

MAIN = "main"
CREW = ("ann", "bob", "cid")


def _db():
    from hermes_cli.kanban_db_connect import connect

    return connect()


def _team(s, req: str, tasks: list) -> tuple:
    kids = {n: spawn(s, req, MAIN, "teammate %s" % n, "sa-%s" % n, name=n) for n in CREW}
    mod = s.module("team")
    return mod, mod.create_team(MAIN, list(CREW), tasks), kids


def _task(title: str, verify: str = "true", deps=(), files=()) -> dict:
    return {"title": title, "verify": verify, "depends_on": list(deps), "files": list(files)}


def _finish(s, task_id: str) -> str:
    import hermes_cli.kanban_db as kb

    conn = _db()
    task = kb.get_task(conn, task_id)
    kb.complete_task(conn, task_id, summary="done", fire_lifecycle_hook=False)
    s.fire("kanban_task_completed", task_id=task_id, board=None, assignee=task.assignee, run_id=None,
           profile_name="default", summary="done")
    return kb.get_task(conn, task_id).status


def _title(task_id: str) -> str:
    import hermes_cli.kanban_db as kb

    return kb.get_task(_db(), task_id).title


def check_req_023(load, env, monkeypatch) -> None:
    req = "REQ-023"
    rec = DelegateRecorder(monkeypatch)
    s = load()
    mod, team, kids = _team(s, req, [_task("A"), _task("B", deps=["A"]), _task("C")])
    got = {n: mod.claim_next(team, n) for n in CREW}
    titles = {n: _title(t) for n, t in got.items() if t}
    require(req, sorted(titles.values()) == ["A", "C"], "claims ignore the dependency: %s" % titles)
    import hermes_cli.kanban_db as kb

    profiles = {"default", *(p.name for p in (env.hermes_home / "profiles").glob("*"))}
    lane = kb.get_task(_db(), got["ann"]).assignee
    require(req, lane and lane not in profiles, "the team lane %r is a Hermes profile" % lane)
    who = next(n for n, t in titles.items() if t == "A")
    require(req, _finish(s, got[who]) == "review", "a verified task does not wait in Review")
    mod.request_changes(team, got[who], "rename the helper")
    require(req, kb.get_task(_db(), got[who]).status in ("ready", "todo", "running"),
            "request-changes does not reopen the task")
    require(req, any("rename the helper" in str(c.get("message")) for c in rec.to(kids[who].sid)),
            "request-changes does not send the feedback to the teammate")


def check_req_024(load, env, monkeypatch) -> None:
    req = "REQ-024"
    DelegateRecorder(monkeypatch)
    s = load()
    mod, team, _ = _team(s, req, [_task("A"), _task("B"), _task("C")])
    first, other = mod.claim_next(team, "ann"), mod.claim_next(team, "bob")
    _finish(s, first)
    nxt = mod.claim_next(team, "ann")
    require(req, nxt and nxt not in (first, other), "after finishing, ann claimed %r" % nxt)


def check_req_025(load, env, monkeypatch) -> None:
    req = "REQ-025"
    rec = DelegateRecorder(monkeypatch)
    s = load()
    mod, team, kids = _team(s, req, [_task("bad", verify="false")])
    status = _finish(s, mod.claim_next(team, "ann"))
    require(req, status in ("ready", "todo", "blocked"), "a task failing verification ends as %r" % status)
    require(req, rec.to(kids["ann"].sid), "the verification failure is not sent back to the teammate")


def check_req_026(load, env, monkeypatch) -> None:
    req = "REQ-026"
    import hermes_cli.kanban_db as kb

    rec = DelegateRecorder(monkeypatch)
    s = load()
    mod, team, kids = _team(s, req, [_task("A")])
    task_id = mod.claim_next(team, "ann")
    for _ in range(2):
        stop(s, MAIN, kids["ann"])
    require(req, len(rec.to(kids["ann"].sid)) == 1, "the idle teammate got %d nudges" % len(rec.to("sa-ann")))
    conn = _db()
    conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (task_id,))
    conn.commit()
    kb.release_stale_claims(conn)
    require(req, kb.get_task(conn, task_id).status == "ready", "the task does not return after the claim timeout")


def check_req_027(load, env, monkeypatch) -> None:
    req = "REQ-027"
    import hermes_cli.kanban_db as kb

    DelegateRecorder(monkeypatch)
    s = load()
    mod, team, _ = _team(s, req, [_task("flaky", verify="false")])
    task_id = mod.claim_next(team, "ann")
    _finish(s, task_id)
    again = mod.claim_next(team, "ann")
    require(req, again == task_id, "a task that failed once cannot be claimed again")
    _finish(s, again)
    task = kb.get_task(_db(), task_id)
    require(req, task.status == "blocked" and task.block_kind == "needs_input",
            "a twice-failed task is %s/%s, not blocked with needs_input" % (task.status, task.block_kind))


def check_req_028(load, env, monkeypatch) -> None:
    req = "REQ-028"
    DelegateRecorder(monkeypatch)
    s = load()
    mod, team, _ = _team(s, req, [_task("A", files=["src/x.py"]), _task("B", files=["src/x.py"]),
                                  _task("C", files=["src/y.py"])])
    claimed = {_title(t) for t in (mod.claim_next(team, n) for n in CREW) if t}
    require(req, not {"A", "B"} <= claimed, "two tasks editing src/x.py run at once")
    coord = env.bank / "COORDINATION.md"
    require(req, coord.is_file() and "src/x.py" in coord.read_text(encoding="utf-8"),
            "the file claim is not recorded in COORDINATION.md")
    briefs = [p for p in env.bank.rglob("*.md") if p.name != "COORDINATION.md"
              and all(n in p.read_text(encoding="utf-8") for n in CREW)]
    require(req, briefs, "no team brief naming the teammates is kept in the bank")


def check_req_029(load, env, monkeypatch) -> None:
    req = "REQ-029"
    DelegateRecorder(monkeypatch)
    s = load()
    mod, team, kids = _team(s, req, [_task("A")])
    for lead, label in ((MAIN, "a second team in the session"), (kids["ann"].session, "a nested team")):
        try:
            mod.create_team(lead, ["bob"], [_task("Z")])
        except Exception:  # noqa: BLE001 - any refusal satisfies the requirement
            continue
        violated(req, "%s is not refused" % label)
    call = pre_tool_call(s, "delegate_task", {"tasks": [{"goal": "sub-job"}]}, kids["ann"].session)
    require(req, call.action is None, "a teammate may not launch its own subagent")


def check_req_030(load, env, monkeypatch) -> None:
    req = "REQ-030"
    rec = DelegateRecorder(monkeypatch)
    s = load()
    _team(s, req, [_task("Alpha task"), _task("Beta task")])
    command = s.ctx.commands.get("team")
    require(req, command is not None, "no /team command is registered")
    board = str(command("status"))
    require(req, "Alpha task" in board and "Beta task" in board, "/team status does not show the board")
    command("send bob hi-030")
    require(req, any("hi-030" in str(c.get("message")) for c in rec.to("sa-bob")), "/team send did not deliver")
    command("stop")
    require(req, any(c.get("action") == "stop" for c in rec.calls), "/team stop stops no teammate")


def check_req_031(load, env, monkeypatch) -> None:
    req = "REQ-031"
    rec = DelegateRecorder(monkeypatch)
    s = load()
    api = s.module("api").SubagentsAPI()
    results = [api.spawn("general-purpose", "wf step %d" % n, background=True, root_task="wf") for n in range(5)]
    results += [api.spawn("general-purpose", "uc step %d" % n, background=True, root_task="uc") for n in range(3)]
    require(req, all("\n" not in r.line and r.status in ("running", "queued", "done") for r in results),
            "spawn results are not one-line running/queued results")
    running = sum(r.status == "running" for r in results)
    require(req, running and running == len(rec.calls), "%d running API spawns, %d reached delegate_task"
            % (running, len(rec.calls)))
    require(req, api.limiter() is s.module("limiter").get_limiter(), "the API has its own limiter")
    require(req, (len(api.status("wf")), len(api.status("uc"))) == (5, 3), "status does not list both roots")


def check_req_032(load, env, monkeypatch) -> None:
    req = "REQ-032"
    rec = DelegateRecorder(monkeypatch)
    calls: list = []

    class HarnessRunner:
        def __init__(self, *a, **kw):
            calls.append(("init", a, kw))

        def __getattr__(self, name):
            def method(*a, **kw):
                calls.append((name, a, kw))
                return types.SimpleNamespace(status="done", line="ok", text="ok", summary="ok", exit_code=0)
            return method

    fake = types.ModuleType("harnessrunner")
    fake.HarnessRunner = HarnessRunner
    monkeypatch.setitem(sys.modules, "harnessrunner", fake)
    write_agent(env.hermes_home / "agents", "codexer", "CODEX", model="codex:gpt-5.6-sol")
    api = load().module("api").SubagentsAPI()
    api.spawn("codexer", "port the parser")
    require(req, "gpt-5.6-sol" in repr(calls), "the codex-prefixed agent did not run in the harness")
    require(req, not rec.calls, "the codex-prefixed agent also went through delegate_task")
    monkeypatch.setitem(sys.modules, "harnessrunner", None)
    try:
        result = api.spawn("codexer", "port the parser")
    except Exception:  # noqa: BLE001 - an explicit error is the required outcome
        return
    require(req, result.status == "failed" and "harness" in result.line.lower(),
            "without harness-runner the harness agent does not fail explicitly")
