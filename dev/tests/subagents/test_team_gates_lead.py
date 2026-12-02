"""The lead keeps a running teammate's claim alive, and the team's bank is never taken from HOME or above it
(Task 11 amendments after SA2-TEAM: SPIKE.md § 6 heartbeat_claim; the bank walk-up)."""

import time

import sa_team_gates_fakes
from sa_team_fakes import CREW, MAIN, _held, _kb
from sa_team_gates_fakes import _gtask, live

team_env = sa_team_gates_fakes.team_env
gates_env = sa_team_gates_fakes.gates_env
TTL = 60


def _at(monkeypatch, moment):
    monkeypatch.setattr(time, "time", lambda: moment)


def test_the_lead_renews_a_running_teammates_claim_past_claim_ttl_and_keeps_its_file_locks(gates_env, monkeypatch):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A", files=["a.py"]), _gtask("B", files=["a.py"])],
                                         claim_ttl=TTL)
    start = time.time()
    task_id = gates_env.team.claim_next(team_id, "ann")
    _at(monkeypatch, start + TTL - 5)
    assert gates_env.gates.renew() == 1
    _at(monkeypatch, start + TTL + 5)  # past the first claim's expiry
    kb, conn = _kb()
    kb.release_stale_claims(conn)
    assert kb.get_task(conn, task_id).status == "running"
    assert gates_env.team.claim_next(team_id, "bob") is None and task_id in _held(gates_env)


def test_without_renewal_a_claim_past_claim_ttl_goes_back_to_the_board(gates_env, monkeypatch):
    team_id = gates_env.team.create_team(MAIN, list(CREW), [_gtask("A")], claim_ttl=TTL)
    task_id = gates_env.team.claim_next(team_id, "ann")
    _at(monkeypatch, time.time() + TTL + 5)
    kb, conn = _kb()
    kb.release_stale_claims(conn)
    assert kb.get_task(conn, task_id).status == "ready"


def test_the_renewal_thread_started_by_install_keeps_the_claim_alive(team_env, monkeypatch):
    from subagents import team_gates

    live(team_env, monkeypatch)
    gates = team_gates.install(team_env.s.ctx, renew_every=0.05)
    try:
        team_id = team_env.team.create_team(MAIN, list(CREW), [_gtask("A")], claim_ttl=TTL)
        task_id = team_env.team.claim_next(team_id, "ann")
        kb, conn = _kb()
        conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (task_id,))
        conn.commit()
        deadline = time.monotonic() + 5
        while kb.get_task(conn, task_id).claim_expires == 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert kb.get_task(conn, task_id).claim_expires > time.time()
    finally:
        gates.close()


def test_a_workspace_under_home_without_a_bank_never_uses_the_bank_in_home(team_env):
    home_bank = team_env.env.home / ".memory-bank"
    home_bank.mkdir()
    workspace = team_env.env.home / "work" / "app"
    workspace.mkdir(parents=True)
    team_env.s.ctx.cwd = workspace
    team_id = team_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    assert team_env.team._team(team_id).bank == workspace.resolve() / ".memory-bank"
    assert not list(home_bank.iterdir())


def test_a_bank_in_a_folder_below_home_is_still_found_from_a_subfolder(team_env):
    project = team_env.env.home / "work"
    (project / ".memory-bank").mkdir(parents=True)
    (project / "app").mkdir()
    team_env.s.ctx.cwd = project / "app"
    team_id = team_env.team.create_team(MAIN, list(CREW), [_gtask("A")])
    assert team_env.team._team(team_id).bank == (project / ".memory-bank").resolve()
