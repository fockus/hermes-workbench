"""Request-changes on a card in review: back to its author, or left for the next claimer (Task 10; REQ-024)."""

import pytest
import sa_team_fakes
from sa_team_fakes import CREW, MAIN, _guard, _held, _in_review, _kb, _task, _title

team_env = sa_team_fakes.team_env


def test_request_changes_reopens_a_card_in_review_and_sends_the_feedback_to_its_teammate(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["src/x.py"])])
    task_id = team_env.team.claim_next(team_id, "bob")
    kb, conn = _kb()
    assert kb.request_review(conn, task_id, summary="ready for review", force=True)
    team_env.team.request_changes(team_id, task_id, "rename the helper")
    sent = team_env.rec.to(team_env.kids["bob"].sid)
    assert any("rename the helper" in str(c.get("message")) for c in sent)
    card = kb.get_task(conn, task_id)
    assert card.status == "running" and team_env.team.teammate_of(task_id) == "bob"  # bob took it straight back


def test_request_changes_gives_the_card_back_to_its_author_and_no_other_teammate_can_take_it(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["src/x.py"])])
    task_id = team_env.team.claim_next(team_id, "bob")
    kb, conn = _kb()
    assert kb.request_review(conn, task_id, summary="ready for review", force=True)
    team_env.team.request_changes(team_id, task_id, "rename the helper")
    assert team_env.team.claim_next(team_id, "ann") is None
    assert kb.latest_run(conn, task_id).claim_lock == "%s:bob" % team_id and task_id in _held(team_env)


def test_request_changes_the_author_cannot_take_back_leaves_the_feedback_on_the_card_and_sends_nothing(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["src/x.py"])])
    task_id = team_env.team.claim_next(team_id, "bob")
    kb, conn = _kb()
    assert kb.request_review(conn, task_id, summary="ready for review", force=True)
    team_env.team.release(task_id)
    assert _guard(team_env).acquire("zed", ["src/x.py"], 60)  # someone outside the team edits the file now
    with pytest.raises(team_env.team.TeamRefused, match="feedback"):
        team_env.team.request_changes(team_id, task_id, "rename the helper")
    assert any("rename the helper" in c.body for c in kb.list_comments(conn, task_id))
    assert not any("rename the helper" in str(c.get("message")) for c in team_env.rec.to(team_env.kids["bob"].sid))


def test_request_changes_to_an_author_already_running_another_card_leaves_it_for_the_next_claimer(team_env):
    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["a.py"]), _task("B", files=["b.py"])])
    first = _in_review(team_env, team_id, "bob")
    assert _title(team_env.team.claim_next(team_id, "bob")) == "B"
    with pytest.raises(team_env.team.TeamRefused, match="feedback"):
        team_env.team.request_changes(team_id, first, "rename the helper")
    kb, conn = _kb()
    assert kb.get_task(conn, first).status == "ready" and first not in _held(team_env)
    assert any("rename the helper" in c.body for c in kb.list_comments(conn, first))


def test_request_changes_to_a_lost_author_leaves_the_card_for_the_next_claimer(team_env):
    from dataclasses import replace

    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["a.py"])])
    task_id = _in_review(team_env, team_id, "bob")
    names = team_env.team._parts().messenger.names
    names._set(replace(names.resolve("bob", names.root_of(MAIN)), state="lost"))
    with pytest.raises(team_env.team.TeamRefused, match="feedback"):
        team_env.team.request_changes(team_id, task_id, "rename the helper")
    assert _title(team_env.team.claim_next(team_id, "ann")) == "A"


def test_request_changes_whose_feedback_cannot_be_delivered_puts_the_card_back_with_the_comment(team_env):
    from subagents.messages import TEXT_LIMIT

    team_id = team_env.team.create_team(MAIN, list(CREW), [_task("A", files=["a.py"])])
    task_id = _in_review(team_env, team_id, "bob")
    feedback = "rename the helper " + "x" * TEXT_LIMIT
    with pytest.raises(RuntimeError):
        team_env.team.request_changes(team_id, task_id, feedback)
    kb, conn = _kb()
    assert kb.get_task(conn, task_id).status == "ready" and task_id not in _held(team_env)
    assert any("rename the helper" in c.body for c in kb.list_comments(conn, task_id))
    assert _title(team_env.team.claim_next(team_id, "ann")) == "A"
