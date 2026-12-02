"""Team gates fail closed (Task 11 review round 1): an unverified completion never passes, the card and its
dependents wait while the verification runs, verification output is redacted and bounded, a stop releases nothing
before the teammate exits, and the lead renews only claims of teammates that really run in this process."""

import time

import pytest
import sa_team_gates_fakes
from sa_contract_stock import stop
from sa_team_fakes import CREW, MAIN, _held, _kb
from sa_team_gates_fakes import _done, _gtask, _texts, live

team_env = sa_team_gates_fakes.team_env
gates_env = sa_team_gates_fakes.gates_env


def _status(task_id):
    kb, conn = _kb()
    return kb.get_task(conn, task_id).status


def _stops(env):
    return [c for c in env.rec.calls if c.get("action") == "stop"]


def test_completing_a_failed_card_again_without_a_claim_is_verified_and_cannot_pass(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("flaky", "false")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, task_id).status == "ready"
    card = _done(gates_env, task_id)  # completed again from ready, with no teammate's claim
    assert card.status == "blocked" and card.block_kind == "needs_input"


def test_while_the_verification_runs_the_card_and_its_dependents_wait(gates_env, monkeypatch):
    from subagents import team_gates

    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A"), _gtask("B", deps=["A"])])
    task_id = gates_env.team.claim_next(team_id, "ann")
    seen = {}

    def during(command, cwd, timeout):
        seen["A"], seen["claim"] = _status(task_id), gates_env.team.claim_next(team_id, "bob")
        return True, "exited 0"

    monkeypatch.setattr(team_gates, "verify", during)
    assert _done(gates_env, task_id).status == "review"
    assert seen == {"A": "review", "claim": None}
    kb, conn = _kb()
    kinds = [e.kind for e in kb.list_events(conn, task_id)]
    assert kinds.index("review_requested") > kinds.index("completed")


def test_verification_output_is_redacted_and_never_shows_the_command(gates_env):
    secret = "sk-ant-api03-" + "q" * 40
    command = "echo 'Authorization: Bearer %s'; echo cmd-only-marker >/dev/null; exit 1" % secret
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("leaky", command), _gtask("ok", "echo pass-noise")])
    bad, good = gates_env.team.claim_next(team_id, "ann"), gates_env.team.claim_next(team_id, "bob")
    assert _done(gates_env, bad).status == "ready" and _done(gates_env, good).status == "review"
    kb, conn = _kb()
    said = [c.body for t in (bad, good) for c in kb.list_comments(conn, t)] + _texts(gates_env, "ann")
    said += [str(e.payload) for t in (bad, good) for e in kb.list_events(conn, t)]
    assert any("Authorization" in s for s in said)
    assert not any(secret in s or "cmd-only-marker" in s or "pass-noise" in s for s in said)


def test_undecodable_output_of_a_failing_verification_still_reopens_the_card(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("bytes", "printf '\\377oops'; exit 1")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, task_id).status == "ready"


def test_a_gate_error_blocks_the_card_instead_of_leaving_it_done(gates_env, monkeypatch):
    from subagents import team_gates

    def broken(command, cwd, timeout):
        raise RuntimeError("disk full")

    monkeypatch.setattr(team_gates, "verify", broken)
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    card = _done(gates_env, gates_env.team.claim_next(team_id, "ann"))
    assert card.status == "blocked" and card.block_kind == "needs_input"


def test_team_stop_returns_a_running_card_only_after_its_teammate_exits(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A", files=["a.py"]), _gtask("B", files=["a.py"])])
    task_id = gates_env.team.claim_next(team_id, "ann")
    gates_env.s.ctx.commands["team"]("stop")
    assert _status(task_id) == "running" and task_id in _held(gates_env)
    stop(gates_env.s, MAIN, gates_env.kids["ann"])  # the stopped teammate exits
    assert _status(task_id) == "ready" and task_id not in _held(gates_env)
    assert not [t for t in _texts(gates_env, "ann") if "still assigned" in t]  # a stopped teammate is not nudged


def test_a_failed_stop_keeps_the_claim_and_reports_the_error(gates_env, monkeypatch):
    import tools.delegate_tool as dt

    monkeypatch.setattr(dt, "delegate_task", lambda *a, **kw: '{"error": "not your subagent"}')
    (_, contract), = gates_env.owners
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert "not your subagent" in gates_env.s.ctx.commands["team"]("stop")
    assert contract.stop(task_id, "hung") is False
    assert _status(task_id) == "running"


def test_the_owner_contract_acts_only_on_a_card_its_teammate_still_holds(gates_env):
    (_, contract), = gates_env.owners
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A"), _gtask("B")])
    first = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, first).status == "review"
    second = gates_env.team.claim_next(team_id, "ann")
    assert contract.stop(first, "hung") is False and contract.nudge(first, "hello") is False
    assert not _stops(gates_env) and _status(second) == "running"


def test_a_team_command_from_a_chat_without_a_session_is_refused(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    reply = gates_env.s.ctx.commands["team"]("stop", platform="telegram", session_id="")
    assert "no conversation" in reply.lower() and not _stops(gates_env) and _status(task_id) == "running"


def test_a_teammate_missing_from_the_live_registry_gets_no_renewal(gates_env, monkeypatch):
    import tools.delegate_tool_registry as registry

    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    gates_env.team.claim_next(team_id, "ann")
    assert gates_env.gates.renew() == 1
    monkeypatch.delitem(registry._active_subagents, gates_env.kids["ann"].sid)  # its process is gone
    assert gates_env.gates.renew() == 0


def test_the_renewal_loop_follows_a_claim_ttl_shorter_than_its_period(team_env, monkeypatch):
    from subagents import team_gates

    live(team_env, monkeypatch)
    gates = team_gates.install(team_env.s.ctx)  # the default period, far longer than this team's claim_ttl
    try:
        team_id = team_env.team.create_team(MAIN, list(CREW), [_gtask("A")], claim_ttl=3)
        task_id = team_env.team.claim_next(team_id, "ann")
        team_env.s.fire("kanban_task_claimed", task_id=task_id, board=None, assignee=team_id, run_id=None,
                        profile_name="default")  # as stock claim_task fires it
        time.sleep(4.5)
        kb, conn = _kb()
        kb.release_stale_claims(conn)
        assert kb.get_task(conn, task_id).status == "running"
    finally:
        gates.close()


def test_finished_runs_leave_no_nudge_record(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    stop(gates_env.s, MAIN, gates_env.kids["ann"])
    assert _done(gates_env, task_id).status == "review"
    gates_env.gates.renew()
    assert not gates_env.gates._nudged


def test_verify_keeps_only_a_bounded_tail_of_a_large_output(tmp_path):
    import tracemalloc

    from subagents.team_gates import verify

    tracemalloc.start()
    try:
        passed, detail = verify("head -c 20000000 /dev/zero | tr '\\0' x; echo; echo last-line; exit 1", str(tmp_path))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert not passed and "last-line" in detail and len(detail) <= 1600
    assert peak < 4_000_000


def test_verify_returns_soon_after_its_timeout_when_a_detached_child_holds_the_output(tmp_path):
    from subagents.team_gates import verify

    start = time.monotonic()
    passed, detail = verify("perl -MPOSIX -e 'fork and exit; setsid(); sleep 8'; sleep 30", str(tmp_path), timeout=1)
    assert not passed and "timed out" in detail and time.monotonic() - start < 5


def test_an_interrupted_verification_kills_its_process_group(tmp_path, monkeypatch):
    import os
    import selectors

    from subagents.team_gates import verify

    pidfile, real = tmp_path / "pid", selectors.DefaultSelector

    class Interrupting(real):
        def select(self, timeout=None):
            if pidfile.is_file() and pidfile.read_text().strip():
                raise KeyboardInterrupt
            return super().select(timeout)

    monkeypatch.setattr(selectors, "DefaultSelector", Interrupting)
    with pytest.raises(KeyboardInterrupt):
        verify("sleep 30 & echo $! > %s; wait" % pidfile, str(tmp_path), timeout=20)
    monkeypatch.setattr(selectors, "DefaultSelector", real)
    pid, deadline = int(pidfile.read_text()), time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the verification's background child %d still runs" % pid)
