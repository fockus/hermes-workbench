"""Team gates bind every decision to one submission and one run (Task 11 review round 2): a verification result counts
only for the completion and the command it checked, a stop or a renewal acts only on the run of the agent that claimed
the card, and file locks stay with a running teammate until it has exited."""

import json
import time

import pytest
import sa_team_gates_fakes
from sa_contract_stock import spawn, stop
from sa_team_fakes import CREW, MAIN, _held, _kb, _title
from sa_team_gates_fakes import _done, _gtask, _texts

team_env = sa_team_gates_fakes.team_env
gates_env = sa_team_gates_fakes.gates_env


def _status(task_id):
    kb, conn = _kb()
    return kb.get_task(conn, task_id).status


def _set_verify(task_id, command):
    kb, conn = _kb()
    meta = json.loads(kb.get_task(conn, task_id).body)
    conn.execute("UPDATE tasks SET body = ? WHERE id = ?", (json.dumps({**meta, "verify": command}), task_id))
    conn.commit()


def test_a_card_resubmitted_while_its_verification_runs_gets_its_own_verification(gates_env, monkeypatch):
    from subagents import team_gates

    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    calls = []

    def during(command, cwd, timeout):
        calls.append(command)
        if len(calls) == 1:  # meanwhile the card is reopened, claimed again and completed again
            kb, conn = _kb()
            assert kb.reopen_review_task(conn, task_id)
            assert gates_env.team.claim_next(team_id, "ann") == task_id
            _done(gates_env, task_id)
        return True, "exited 0"

    monkeypatch.setattr(team_gates, "verify", during)
    assert _done(gates_env, task_id).status == "review"
    assert len(calls) == 2


def test_a_verify_command_changed_while_it_runs_is_run_again_before_a_verdict(gates_env, monkeypatch):
    from subagents import team_gates

    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    calls = []

    def during(command, cwd, timeout):
        calls.append(command)
        if len(calls) == 1:
            _set_verify(task_id, "false")
        return command == "true", "exited %d" % (command != "true")

    monkeypatch.setattr(team_gates, "verify", during)
    assert _done(gates_env, task_id).status == "ready" and calls == ["true", "false"]


def test_an_attachment_added_in_review_keeps_the_leads_approval_possible(gates_env, tmp_path):
    marker = tmp_path / "runs"
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A", "echo x >> %s" % marker)])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, task_id).status == "review"
    kb, conn = _kb()
    kb.add_attachment(conn, task_id, filename="notes.txt", stored_path=str(tmp_path / "notes.txt"), size=1,
                      uploaded_by=MAIN)
    assert _done(gates_env, task_id).status == "done" and marker.read_text().count("x") == 1


def test_approving_a_card_whose_verify_command_changed_after_it_passed_verifies_it_again(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    assert _done(gates_env, task_id).status == "review"
    _set_verify(task_id, "false")
    assert _done(gates_env, task_id).status == "ready"


def test_a_dependent_running_when_its_parent_returns_to_verification_keeps_its_files_until_its_teammate_exits(
        gates_env, monkeypatch):
    import hermes_cli.kanban_db as kanban_db

    killed = []
    monkeypatch.setattr(kanban_db, "_terminate_reclaimed_worker", lambda pid, lock, **kw: killed.append(pid) or {})
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A"), _gtask("B", deps=["A"], files=["b.py"]),
                                                            _gtask("C", files=["b.py"])])
    parent = gates_env.team.claim_next(team_id, "ann")
    kb, conn = _kb()
    kb.complete_task(conn, parent, summary="done", fire_lifecycle_hook=False)  # B is ready before the gate runs
    dependent = gates_env.team.claim_next(team_id, "bob")
    assert _title(dependent) == "B"
    conn.execute("UPDATE tasks SET worker_pid = 4242 WHERE id = ?", (dependent,))
    conn.commit()
    gates_env.s.fire("kanban_task_completed", task_id=parent, board=None, assignee=team_id, run_id=None,
                     profile_name="default", summary="done")
    assert _status(dependent) == "todo" and killed == [4242]
    assert any(c.get("action") == "stop" and c.get("subagent_id") == gates_env.kids["bob"].sid
               for c in gates_env.rec.calls)
    assert gates_env.team.claim_next(team_id, "cid") is None  # b.py stays bob's while bob may still write
    stop(gates_env.s, MAIN, gates_env.kids["bob"])
    assert _title(gates_env.team.claim_next(team_id, "cid")) == "C"


def test_a_stop_when_the_teammate_cannot_be_looked_up_keeps_the_claim_and_reports_it(gates_env, monkeypatch):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    names = gates_env.team._parts().messenger.names
    monkeypatch.setattr(names, "resolve", lambda name, root: None)  # the names store could not be read
    reply = gates_env.s.ctx.commands["team"]("stop")
    assert "Not stopped" in reply and "ann" in reply.partition("Not stopped")[2]
    (_, contract), = gates_env.owners
    assert contract.stop(task_id, "hung") is False
    assert _status(task_id) == "running" and task_id in _held(gates_env)


def test_a_teammate_exiting_before_stocks_stop_returns_gets_its_card_back_and_no_nudge(gates_env, monkeypatch):
    import tools.delegate_tool as dt

    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    recorder = dt.delegate_task

    def stock(*args, **kw):
        out = recorder(*args, **kw)
        if kw.get("action") == "stop" and kw.get("subagent_id") == gates_env.kids["ann"].sid:
            stop(gates_env.s, MAIN, gates_env.kids["ann"])  # its subagent_stop arrives before stop returns
        return out

    monkeypatch.setattr(dt, "delegate_task", stock)
    (_, contract), = gates_env.owners
    assert contract.stop(task_id, "hung") is True
    assert _status(task_id) == "ready" and task_id not in _held(gates_env)
    assert not [t for t in _texts(gates_env, "ann") if "still assigned" in t]


def test_a_late_stop_never_frees_a_card_another_run_claimed_meanwhile(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A", files=["a.py"])])
    task_id = gates_env.team.claim_next(team_id, "ann")
    (_, contract), = gates_env.owners
    assert contract.stop(task_id, "hung") is True
    kb, conn = _kb()
    kb.reclaim_task(conn, task_id, reason="operator")  # meanwhile the card went back and bob took it
    assert gates_env.team.claim_next(team_id, "bob") == task_id
    stop(gates_env.s, MAIN, gates_env.kids["ann"])  # ann's exit arrives only now
    assert _status(task_id) == "running" and _held(gates_env)[task_id][0] == "bob"


def test_a_new_agent_with_the_teammates_name_does_not_inherit_its_card(gates_env, monkeypatch):
    import tools.delegate_tool_registry as registry

    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    stop(gates_env.s, MAIN, gates_env.kids["ann"])  # ann goes idle; another agent may now take the name
    spawn(gates_env.s, "TEST", MAIN, "another ann", "sa-ann2", name="ann")
    monkeypatch.delitem(registry._active_subagents, gates_env.kids["ann"].sid)
    monkeypatch.setitem(registry._active_subagents, "sa-ann2", {"subagent_id": "sa-ann2"})
    assert gates_env.gates.renew() == 0
    (_, contract), = gates_env.owners
    assert contract.stop(task_id, "hung") is False and contract.nudge(task_id, "hello") is False
    assert not gates_env.rec.to("sa-ann2")


def test_claim_ttls_below_stocks_whole_second_margin_are_refused_and_renewals_come_before_expiry(gates_env,
                                                                                               monkeypatch):
    from subagents.team_specs import TeamRefused

    for ttl in (1, 2):
        with pytest.raises(TeamRefused):
            gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")], claim_ttl=ttl)
    monkeypatch.setattr(time, "time", lambda: 100.999)
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")], claim_ttl=3)
    task_id = gates_env.team.claim_next(team_id, "ann")
    kb, conn = _kb()
    expires, period = kb.get_task(conn, task_id).claim_expires, gates_env.gates.period(60)
    assert 100.999 + 2 * period < expires - 0.5  # a pass may run one period late and still renew in time


def test_a_finished_run_leaves_no_nudge_record_without_the_renewal_loop(gates_env):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    task_id = gates_env.team.claim_next(team_id, "ann")
    stop(gates_env.s, MAIN, gates_env.kids["ann"])
    assert gates_env.gates._nudged
    assert _done(gates_env, task_id).status == "review"
    assert not gates_env.gates._nudged
