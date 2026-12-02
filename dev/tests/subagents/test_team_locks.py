"""File locks and board claims taken through mb-lock.sh and mb-coord.sh (Task 10; REQ-028)."""

import pytest
import sa_team_fakes
from sa_team_fakes import CREW, MAIN, _finish, _guard, _held, _kb, _task, _title

team_env = sa_team_fakes.team_env


def test_two_tasks_on_the_same_file_never_run_at_once_and_the_claim_is_on_the_board(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["src/x.py"]),
                                                           _task("B", files=["./src/x.py"]),
                                                           _task("C", files=["src/y.py"])])
    claims = {n: team_env.team.claim_next(team_id, n) for n in CREW}
    assert sorted(_title(t) for t in claims.values() if t) == ["A", "C"] and claims["cid"] is None
    bank = team_env.env.bank
    assert "src/x.py" in (bank / "COORDINATION.md").read_text(encoding="utf-8")
    assert list((bank / ".locks").rglob("*.lock")), "no mb-lock lock in the bank"
    _finish(claims["ann"])
    later = team_env.team.claim_next(team_id, "cid")
    assert _title(later) == "B"


def test_file_locks_ignore_the_case_of_the_path(team_env):
    guard = _guard(team_env)
    assert guard.acquire("ann", ["x/A.py"], 60)
    assert guard.acquire("bob", ["x/a.py"], 60) is None


def test_a_lock_failure_on_a_later_file_releases_the_earlier_ones(team_env, monkeypatch):
    from subagents.team_files import FileGuard, FileGuardError

    guard, real, calls = _guard(team_env), FileGuard._run, []

    def flaky(self, script, *args, **kw):
        calls.append(args[0])
        if args[0] == "acquire" and calls.count("acquire") == 2:
            raise FileGuardError("mb-lock.sh acquire exited 2")
        return real(self, script, *args, **kw)

    monkeypatch.setattr(FileGuard, "_run", flaky)
    with pytest.raises(FileGuardError):
        guard.acquire("ann", ["a.py", "b.py"], 60)
    monkeypatch.setattr(FileGuard, "_run", real)
    assert guard.acquire("bob", ["a.py"], 60)


def test_a_failing_release_keeps_the_tokens_for_the_next_claim(team_env, monkeypatch):
    from subagents.team_files import FileGuard, FileGuardError

    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["x.py"]), _task("B", files=["x.py"])])
    first = team_env.team.claim_next(team_id, "ann")
    _finish(first)
    real = FileGuard.release

    def broken(self, held):
        raise FileGuardError("mb-lock.sh release exited 2")

    monkeypatch.setattr(FileGuard, "release", broken)
    with pytest.raises(FileGuardError):
        team_env.team.claim_next(team_id, "bob")
    assert first in _held(team_env)
    monkeypatch.setattr(FileGuard, "release", real)
    assert _title(team_env.team.claim_next(team_id, "bob")) == "B" and first not in _held(team_env)


def test_a_failing_board_note_still_returns_the_claimed_card_with_its_locks(team_env, monkeypatch):
    from subagents.team_files import FileGuard, FileGuardError

    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["x.py"])])
    real = FileGuard._run

    def no_board(self, script, *args, **kw):
        if script == "mb-coord.sh":
            raise FileGuardError("mb-coord.sh append exited 1")
        return real(self, script, *args, **kw)

    monkeypatch.setattr(FileGuard, "_run", no_board)
    task_id = team_env.team.claim_next(team_id, "ann")
    assert task_id and _held(team_env)[task_id][1]


def test_the_locks_of_an_archived_card_are_freed_at_the_next_claim(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["x.py"]), _task("B", files=["x.py"])])
    first = team_env.team.claim_next(team_id, "ann")
    _finish(first)
    kb, conn = _kb()
    assert kb.archive_task(conn, first)
    assert _title(team_env.team.claim_next(team_id, "bob")) == "B"


def test_two_spellings_of_one_file_in_one_card_do_not_block_the_card(team_env):
    guard = _guard(team_env)
    assert guard.acquire("ann", ["x/A.py", "x/a.py"], 60)
    assert guard.acquire("bob", ["x/a.py"], 60) is None


def test_file_locks_treat_nfc_and_nfd_spellings_as_one_file(team_env):
    import unicodedata

    guard, name = _guard(team_env), "café.py"
    nfd = unicodedata.normalize("NFD", name)
    assert guard.acquire("ann", [name], 60)
    assert guard.acquire("bob", [nfd], 60) is None


def test_a_temp_file_error_on_a_later_lock_releases_the_earlier_ones(team_env, monkeypatch):
    import subagents.team_files as tf

    guard, real, calls = _guard(team_env), tf.tempfile.NamedTemporaryFile, []

    def flaky(*args, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("no space left on device")
        return real(*args, **kw)

    monkeypatch.setattr(tf.tempfile, "NamedTemporaryFile", flaky)
    with pytest.raises(tf.FileGuardError):
        guard.acquire("ann", ["a.py", "b.py"], 60)
    assert guard.acquire("bob", ["a.py"], 60)
