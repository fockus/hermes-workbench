"""Team creation, claim order, lane cards, brief and refusals (Task 10; REQ-023, REQ-024, REQ-029)."""

import json
import sys
import types

import pytest
import sa_team_fakes
from sa_contract_stock import pre_tool_call
from sa_team_fakes import CREW, MAIN, _finish, _kb, _task, _title

team_env = sa_team_fakes.team_env


def test_six_tasks_with_dependencies_are_claimed_only_after_their_parents_are_done(team_env):
    tasks = [_task("A"), _task("B", ["A"]), _task("C", ["A", "B"]), _task("D"), _task("E", ["D"]), _task("F")]
    parents = {t["title"]: set(t["depends_on"]) for t in tasks}
    team_id = team_env.team.create_team(MAIN, list(CREW), tasks)
    done, order = set(), []
    for _ in range(10):
        claimed = [t for t in (team_env.team.claim_next(team_id, n) for n in CREW) if t]
        for task_id in claimed:
            title = _title(task_id)
            assert parents[title] <= done, "%s claimed before %s" % (title, parents[title] - done)
            order.append(title)
        for task_id in claimed:
            _finish(task_id)
            done.add(_title(task_id))
        if len(done) == 6:
            break
    assert sorted(order) == list("ABCDEF") and order.index("C") > order.index("B") > order.index("A")


def test_a_busy_teammate_claims_nothing_and_a_finished_one_claims_the_next_unblocked_task(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A"), _task("B"), _task("C", ["B"])])
    first = team_env.team.claim_next(team_id, "ann")
    assert team_env.team.claim_next(team_id, "ann") is None
    other = team_env.team.claim_next(team_id, "bob")
    _finish(first)
    assert team_env.team.claim_next(team_id, "ann") is None  # C still waits for B
    _finish(other)
    nxt = team_env.team.claim_next(team_id, "ann")
    assert _title(nxt) == "C" and team_env.team.teammate_of(nxt) == "ann"


@pytest.mark.parametrize("size", [2, 6])
def test_a_team_of_fewer_than_three_or_more_than_five_teammates_is_refused(team_env, size):
    crew = [*CREW, "dan", "eve", "fay"][:size]
    with pytest.raises(team_env.team.TeamRefused, match="3 to 5"):
        team_env.team.create_team(MAIN, crew, [_task("A")])


def test_unknown_teammates_and_dependencies_are_refused(team_env):
    with pytest.raises(team_env.team.TeamRefused, match="zed"):
        team_env.team.create_team(MAIN, ["ann", "bob", "zed"], [_task("A")])
    with pytest.raises(team_env.team.TeamRefused, match="Q"):
        team_env.team.create_team(MAIN, list(CREW), [_task("A", ["Q"])])
    with pytest.raises(team_env.team.TeamRefused, match="outside"):
        team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["../etc/passwd"])])


def test_a_second_team_in_the_session_and_a_team_led_by_a_teammate_are_refused(team_env):
    team_env.team.create_team(MAIN, list(CREW), [_task("A")])
    with pytest.raises(team_env.team.TeamRefused, match="one team"):
        team_env.team.create_team(MAIN, list(CREW), [_task("Z")])
    with pytest.raises(team_env.team.TeamRefused, match="nested"):
        team_env.team.create_team(team_env.kids["ann"].session, ["bob", "cid", "ann"], [_task("Z")])


def test_a_teammate_may_launch_its_own_subagent(team_env):
    team_env.team.create_team(MAIN, list(CREW), [_task("A")])
    call = pre_tool_call(team_env.s, "delegate_task", {"tasks": [{"goal": "sub-job"}]}, team_env.kids["ann"].session)
    assert call.action is None


def test_the_lane_assignee_is_not_a_profile_and_the_card_carries_claim_time_and_timeout(team_env):
    (team_env.env.hermes_home / "profiles" / "team").mkdir(parents=True)
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A")])
    task_id = team_env.team.claim_next(team_id, "ann")
    kb, conn = _kb()
    card = kb.get_task(conn, task_id)
    profiles = {"default", *(p.name for p in (team_env.env.hermes_home / "profiles").iterdir())}
    assert card.assignee == team_id and card.assignee not in profiles
    meta = json.loads(card.body)
    assert card.started_at and card.claim_expires == card.started_at + meta["claim_ttl"]


def test_the_team_brief_naming_lead_and_teammates_is_kept_in_the_bank(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("Write the parser")])
    brief = (team_env.env.bank / "teams" / ("%s.md" % team_id)).read_text(encoding="utf-8")
    assert all(n in brief for n in CREW) and "Write the parser" in brief and MAIN in brief


def test_a_team_started_in_a_workspace_subfolder_locks_in_the_bank_above_it(team_env, monkeypatch):
    def resolve_bank(cwd):
        from pathlib import Path

        start = Path(cwd)
        return next(p / ".memory-bank" for p in (start, *start.parents) if (p / ".memory-bank").is_dir()), "folder"

    team_env.env.bank.mkdir()
    (team_env.env.project / "src").mkdir()
    team_env.s.ctx.cwd = team_env.env.project / "src"  # the lead session works in a subfolder
    monkeypatch.setitem(sys.modules, "hermes_plugins.memory_bank", types.SimpleNamespace(resolve_bank=resolve_bank))
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A")])
    assert team_env.team._team(team_id).bank == team_env.env.bank.resolve()
    team_env.team._state().teams.clear()  # rebuilt from the cards, as another process does
    assert team_env.team._team(team_id).bank == team_env.env.bank.resolve()
    assert (team_env.env.bank / "teams" / ("%s.md" % team_id)).is_file()


def test_a_files_or_depends_on_string_is_refused_before_any_card_is_made(team_env):
    with pytest.raises(team_env.team.TeamRefused, match="lists of strings"):
        team_env.team.create_team(MAIN, list(CREW), [{"title": "A", "files": "README.md"}])
    kb, conn = _kb()
    assert not kb.list_tasks(conn, include_archived=True)


def test_a_failing_brief_publishes_no_cards_and_a_retry_succeeds(team_env, monkeypatch):
    def broken(*args, **kw):
        raise OSError("disk full")

    real = team_env.team.write_brief
    monkeypatch.setattr(team_env.team, "write_brief", broken)
    with pytest.raises(OSError):
        team_env.team.create_team(MAIN, list(CREW), [_task("A")])
    kb, conn = _kb()
    assert not kb.list_tasks(conn, include_archived=True)
    monkeypatch.setattr(team_env.team, "write_brief", real)
    assert team_env.team.create_team(MAIN, list(CREW), [_task("A")])


def test_a_rotated_lead_session_cannot_open_a_second_team(team_env):
    team_env.team.create_team(MAIN, list(CREW), [_task("A")])
    team_env.team._parts().messenger.callers.alias("main-rotated", MAIN)
    with pytest.raises(team_env.team.TeamRefused, match="one team"):
        team_env.team.create_team("main-rotated", list(CREW), [_task("Z")])


def test_a_lost_teammate_is_refused_and_gets_no_card(team_env):
    from dataclasses import replace

    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A"), _task("B")])
    names = team_env.team._parts().messenger.names
    names._set(replace(names.resolve("ann", names.root_of(MAIN)), state="lost"))
    assert team_env.team.claim_next(team_id, "ann") is None
    _finish(team_env.team.claim_next(team_id, "bob"))
    with pytest.raises(team_env.team.TeamRefused, match="lost"):
        team_env.team.create_team(MAIN, list(CREW), [_task("Z")])


def test_without_the_memory_bank_plugin_a_team_in_a_subfolder_uses_the_bank_above_it(team_env):
    team_env.env.bank.mkdir()
    (team_env.env.project / "src").mkdir()
    team_env.s.ctx.cwd = team_env.env.project / "src"
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A")])
    assert team_env.team._team(team_id).bank == team_env.env.bank.resolve()
    assert not (team_env.env.project / "src" / ".memory-bank").exists()


@pytest.mark.parametrize("task", [{"title": "A", "files": [{"path": "src/x.py"}]}, {"title": "A", "files": [""]},
                                  {"title": "A", "depends_on": [1]}, {"title": "A", "files": {"src/x.py": 1}}])
def test_files_or_depends_on_items_that_are_not_non_empty_strings_are_refused(team_env, task):
    with pytest.raises(team_env.team.TeamRefused, match="lists of strings"):
        team_env.team.create_team(MAIN, list(CREW), [task])
