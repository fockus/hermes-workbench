"""The backstop's scope (REQ-012, AGR-035): only the task branch may move; the default branch of whatever remote the
tree has is protected; a git that fails for a reason other than "not a repository" fails the step closed."""

import pytest
from hr_steps import git, git_tree, make_spec

from harnessrunner.api import Runner


def run(fake_bin, tmp_path, actions):
    fake_bin.install("claude", runs=[{"actions": actions}])
    return Runner().run_step(make_spec(tmp_path))


def test_a_writer_that_fast_forwards_another_existing_branch_fails(fake_bin, tmp_path):
    tree = git_tree(tmp_path)  # on run/feature
    git(tree, "branch", "release", "main")
    git(tree, "commit", "-q", "--allow-empty", "-m", "task work")

    result = run(fake_bin, tmp_path, [["git", "checkout", "-q", "release"],
                                      ["git", "merge", "-q", "--ff-only", "run/feature"]])

    assert result.exit_status != 0 and "refs/heads/release" in result.reply


def test_a_new_branch_the_writer_creates_and_commits_on_passes(fake_bin, tmp_path):
    git_tree(tmp_path)

    result = run(fake_bin, tmp_path, [["git", "checkout", "-q", "-b", "scratch"],
                                      ["git", "commit", "-q", "--allow-empty", "-m", "scratch work"]])

    assert result.exit_status == 0, result.reply


@pytest.mark.parametrize("remote", ["upstream", "origin"])
def test_the_default_branch_of_a_remote_not_named_origin_is_protected(fake_bin, tmp_path, remote):
    tree = git_tree(tmp_path)
    git(tree, "remote", "rename", "origin", remote) if remote != "origin" else None
    git(tree, "branch", "trunk", "main")
    git(tree, "push", "-q", remote, "trunk")
    git(tree, "fetch", "-q", remote)
    git(tree, "symbolic-ref", "refs/remotes/%s/HEAD" % remote, "refs/remotes/%s/trunk" % remote)
    git(tree, "checkout", "-q", "trunk")  # the step starts on the default branch itself

    result = run(fake_bin, tmp_path, [["git", "commit", "-q", "--allow-empty", "-m", "onto trunk"]])

    assert result.exit_status != 0 and "refs/heads/trunk moved" in result.reply


def test_a_broken_git_config_fails_the_step_before_the_harness_starts(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    with open(tree / ".git" / "config", "a") as fh:
        fh.write("[core\n")  # git exits 128 on every command: not "outside git"
    fake_bin.install("claude")

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status != 0 and fake_bin.runs("claude") == []


def test_a_commit_made_in_another_open_worktree_on_an_existing_branch_does_not_fail_the_writer(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    git(tree, "branch", "release", "main")
    other = tmp_path / "other"
    git(tree, "worktree", "add", "-q", "--detach", str(other), "main")  # open before the step, on no branch
    commit = ["git", "-C", str(other), "-c", "user.name=o", "-c", "user.email=o@example.invalid", "commit", "-q",
              "--allow-empty", "-m", "other session"]

    result = run(fake_bin, tmp_path, [["git", "-C", str(other), "checkout", "-q", "release"], commit])

    assert result.exit_status == 0, result.reply
