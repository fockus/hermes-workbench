"""Writers may merge and rebase on the task branch, the branch checked out when the step starts (AGR-035); the
default branch stays protected and other branches keep their rewrite check (REQ-011, REQ-012)."""

import json
from pathlib import Path

import pytest
from hr_steps import git, git_tree, make_spec, opt

from harnessrunner import guard
from harnessrunner.api import Runner

COMMIT = ["git", "commit", "-q", "--allow-empty", "-m"]


def side_commit(tree: Path, parent: str, message: str) -> str:
    return git(tree, "commit-tree", "%s^{tree}" % parent, "-p", parent, "-m", message)


def run(fake_bin, tmp_path, actions, name="claude", **overrides):
    fake_bin.install(name, runs=[{"actions": actions}])
    result = Runner().run_step(make_spec(tmp_path, harness="claude-code" if name == "claude" else name,
                                         **overrides))
    assert all(a["rc"] == 0 for a in fake_bin.actions(name)), fake_bin.actions(name)
    return result, fake_bin.runs(name)[-1]


def test_a_writer_may_rebase_the_task_branch_onto_main_and_merge_into_it(fake_bin, tmp_path):
    tree = git_tree(tmp_path)  # on run/feature
    git(tree, *COMMIT[1:], "task work")
    git(tree, "update-ref", "refs/heads/main", side_commit(tree, "main", "main moved on"))
    git(tree, "branch", "side", side_commit(tree, "main", "side work"))
    main = git(tree, "rev-parse", "main")

    result, _ = run(fake_bin, tmp_path, [["git", "rebase", "-q", "main"],
                                         ["git", "merge", "-q", "--no-edit", "side"]])

    assert result.exit_status == 0, result.reply
    assert git(tree, "rev-parse", "main") == main
    assert git(tree, "log", "--format=%s", "run/feature").splitlines()[:2] == ["Merge branch 'side' into run/feature",
                                                                              "task work"]


@pytest.mark.parametrize("actions, named", [
    ([["git", "checkout", "-q", "main"], ["git", "merge", "-q", "--no-edit", "run/feature"]], "refs/heads/main moved"),
    ([["git", "rebase", "-q", "main", "other"]], "refs/heads/other was rewritten"),
    ([["git", "update-ref", "refs/heads/run/feature", "HEAD~1"]], "refs/heads/run/feature was rewritten"),
])
def test_a_merge_into_main_a_rebase_of_another_branch_or_dropped_task_commits_fail_the_step(
        fake_bin, tmp_path, actions, named):
    tree = git_tree(tmp_path)
    git(tree, *COMMIT[1:], "task work")
    git(tree, "branch", "other", side_commit(tree, "main", "other work"))
    git(tree, "update-ref", "refs/heads/main", side_commit(tree, "main", "main moved on"))

    result, _ = run(fake_bin, tmp_path, actions)

    assert result.exit_status != 0 and named in result.reply


def test_a_commit_on_main_fails_the_step_when_the_task_branch_is_main(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    git(tree, "checkout", "-q", "main")  # the step starts on main: main is the task branch

    result, _ = run(fake_bin, tmp_path, [[*COMMIT, "on main"]])

    assert result.exit_status != 0 and "refs/heads/main moved" in result.reply


def test_writers_are_not_denied_merge_or_rebase_and_keep_the_other_denials(fake_bin, tmp_path):
    git_tree(tmp_path)

    _, claude = run(fake_bin, tmp_path, [])
    guard.native_args("pi", False, (".env*",), tmp_path)

    deny = json.loads(Path(opt(claude["argv"], "--settings")).read_text())["permissions"]["deny"]
    commands = json.loads((tmp_path / "guard-rules.json").read_text())["commands"]
    assert not any("git merge" in rule or "git rebase" in rule for rule in deny + commands)
    assert {"Bash(git push:*)", "Bash(git reset --hard:*)", "Bash(git branch -D:*)"} <= set(deny)
    assert {"git push", "git reset --hard", "git branch -D"} <= set(commands)
