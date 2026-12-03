"""Team gates: verification after completion, Review, change requests, idle nudges, needs_input, the owner contract
and /team (Task 11; REQ-025, REQ-026, REQ-027, REQ-030). The gates are installed with ``team_gates.install`` on the
recording context the plugin registered into; kanban.db, the workspace and its bank are temporary."""

import sa_team_gates_fakes
from sa_contract_stock import stop
from sa_team_fakes import CREW, MAIN, _held, _kb, _title
from sa_team_gates_fakes import _done, _gtask, _texts

team_env = sa_team_gates_fakes.team_env
gates_env = sa_team_gates_fakes.gates_env


def test_a_failing_verification_reopens_the_task_with_the_reason_and_tells_the_teammate(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("bad", "echo broken-build; exit 3", files=["a.py"])])
    task_id = gates_env.team.claim_next(team_id, "ann")
    card = _done(gates_env, task_id)
    kb, conn = _kb()
    assert card.status == "ready" and task_id not in _held(gates_env)
    assert any("broken-build" in c.body for c in kb.list_comments(conn, task_id))
    assert any("broken-build" in t and "bad" in t for t in _texts(gates_env, "ann"))


def test_a_passing_verification_leaves_the_task_in_review_and_its_dependents_wait(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A", "test -d .memory-bank"), _gtask("B", deps=["A"])])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, task_id).status == "review"
    assert gates_env.team.claim_next(team_id, "bob") is None  # B waits until the lead approves A
    assert not _texts(gates_env, "ann")


def test_the_leads_approval_of_a_card_in_review_is_not_verified_again_and_frees_its_dependents(gates_env, tmp_path):
    marker = tmp_path / "runs"
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A", "echo x >> %s" % marker), _gtask("B", deps=["A"])])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, task_id).status == "review"
    assert _done(gates_env, task_id).status == "done"  # the lead approves: stock completes the card from Review
    assert marker.read_text().count("x") == 1
    assert _title(gates_env.team.claim_next(team_id, "bob")) == "B"


def test_a_change_request_after_review_continues_the_teammate_with_the_feedback(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A", files=["a.py"])])
    task_id = gates_env.team.claim_next(team_id, "bob")
    assert _done(gates_env, task_id).status == "review"
    gates_env.team.request_changes(team_id, task_id, "rename the helper")
    kb, conn = _kb()
    assert kb.get_task(conn, task_id).status == "running" and gates_env.team.teammate_of(task_id) == "bob"
    assert any("rename the helper" in t for t in _texts(gates_env, "bob"))


def test_an_idle_teammate_is_nudged_once_and_its_task_returns_after_the_claim_timeout(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    for _ in range(2):
        stop(gates_env.s, MAIN, gates_env.kids["ann"])
    nudges = _texts(gates_env, "ann")
    assert len(nudges) == 1 and "A" in nudges[0]
    assert gates_env.gates.renew() == 0  # ann is idle: the lead does not keep its claim alive
    kb, conn = _kb()
    conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (task_id,))
    conn.commit()
    kb.release_stale_claims(conn)
    assert kb.get_task(conn, task_id).status == "ready"


def test_a_teammate_without_a_running_card_is_not_nudged(gates_env):
    gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    stop(gates_env.s, MAIN, gates_env.kids["cid"])
    assert not _texts(gates_env, "cid")


def test_a_second_failure_blocks_the_task_with_needs_input(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("flaky", "false")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, task_id).status == "ready"
    assert gates_env.team.claim_next(team_id, "ann") == task_id
    card = _done(gates_env, task_id)
    assert card.status == "blocked" and card.block_kind == "needs_input"
    assert len(_texts(gates_env, "ann")) == 2


def test_the_owner_contract_of_the_team_lane_answers_a_heartbeat_nudge(gates_env):
    (lane_match, contract), = gates_env.owners
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "bob")
    import fnmatch

    assert fnmatch.fnmatch(team_id, lane_match)
    assert contract.nudge(task_id, "no progress for 30 min") is True
    assert any("no progress for 30 min" in t for t in _texts(gates_env, "bob"))
    assert contract.continue_(task_id) is True and len(_texts(gates_env, "bob")) == 2
    assert contract.nudge("t_unknown", "hello") is False


def test_the_owner_contract_stops_and_escalates_a_team_card(gates_env):
    (_, contract), = gates_env.owners
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A"), _gtask("B")])
    first, second = gates_env.team.claim_next(team_id, "ann"), gates_env.team.claim_next(team_id, "bob")
    assert contract.stop(first, "hung") is True
    kb, conn = _kb()
    assert kb.get_task(conn, first).status == "running"  # until the stopped teammate exits
    stop(gates_env.s, MAIN, gates_env.kids["ann"])
    assert kb.get_task(conn, first).status == "ready"
    assert any(c.get("action") == "stop" and c.get("subagent_id") == gates_env.kids["ann"].sid
               for c in gates_env.rec.calls)
    assert contract.escalate(second, "heartbeat_stale", "no heartbeat") is True
    card = kb.get_task(conn, second)
    assert card.status == "blocked" and card.block_kind == "needs_input"


def test_without_kanban_heartbeat_the_owner_contract_is_skipped_quietly(team_env, monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "heartbeat.api", None)
    from subagents import team_gates

    team_gates.install(team_env.s.ctx, renew_every=0)
    assert "team" in team_env.s.ctx.commands and not team_env.env.warned("heartbeat")


def test_team_status_lists_the_board_and_send_and_stop_reach_the_teammates(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("Alpha task"), _gtask("Beta task")])
    gates_env.team.claim_next(team_id, "ann")
    command = gates_env.s.ctx.commands["team"]
    board = command("status")
    assert team_id in board and "Alpha task" in board and "Beta task" in board and "ann" in board
    command("send bob hi-there")
    assert any("hi-there" in t for t in _texts(gates_env, "bob"))
    command("stop")
    stopped = {c.get("subagent_id") for c in gates_env.rec.calls if c.get("action") == "stop"}
    assert stopped == {k.sid for k in gates_env.kids.values()}
    stop(gates_env.s, MAIN, gates_env.kids["ann"])  # the stopped teammate exits
    kb, conn = _kb()
    assert all(c.status != "running" for c in kb.list_tasks(conn, assignee=team_id))


def test_team_commands_without_a_team_say_so(gates_env):
    command = gates_env.s.ctx.commands["team"]
    assert "no open team" in command("status").lower()
    assert "usage" in command("dance").lower()


def test_the_leads_turn_shows_team_progress_once_per_change(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A"), _gtask("B")])
    first = gates_env.s.fire("pre_llm_call", session_id=MAIN, user_message="hi")
    assert any(team_id in r.get("context", "") and "2 ready" in r["context"] for r in first)
    assert not any(team_id in r.get("context", "") for r in gates_env.s.fire("pre_llm_call", session_id=MAIN))
    gates_env.team.claim_next(team_id, "ann")
    again = gates_env.s.fire("pre_llm_call", session_id=MAIN)
    assert any("1 running" in r.get("context", "") for r in again)
    child = gates_env.s.fire("pre_llm_call", session_id=gates_env.kids["ann"].session)
    assert not any(team_id in r.get("context", "") for r in child)
