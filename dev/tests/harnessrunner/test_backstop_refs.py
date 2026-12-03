"""The backstop's ref rules (G6): the remote's default branch is protected by its full name (`trunk`, `release/x`),
also where it is checked out in another worktree; only worktrees that existed before the step are skipped; a fetch
passes."""

import pytest
from hr_steps import git, git_tree, make_spec

from harnessrunner.api import Runner

COMMIT = ["git", "commit", "-q", "--allow-empty", "-m", "step work"]


def run(fake_bin, tmp_path, actions):
    fake_bin.install("claude", runs=[{"actions": actions}])
    result = Runner().run_step(make_spec(tmp_path))
    assert all(a["rc"] == 0 for a in fake_bin.actions("claude")), fake_bin.actions("claude")
    return result


@pytest.mark.parametrize("default", ["trunk", "release/x"])
def test_a_writer_that_moves_the_remotes_default_branch_fails_even_where_another_worktree_has_it(
        fake_bin, tmp_path, default):
    tree = git_tree(tmp_path)
    git(tree, "branch", default, "main")
    git(tree, "push", "-q", "origin", default)
    git(tree, "fetch", "-q", "origin")
    git(tree, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/" + default)
    git(tree, "worktree", "add", "-q", str(tmp_path / "other"), default)

    result = run(fake_bin, tmp_path, [COMMIT, ["git", "update-ref", "refs/heads/" + default, "HEAD"]])

    assert result.exit_status != 0 and "refs/heads/%s moved" % default in result.reply


def test_a_worktree_added_during_the_step_does_not_hide_a_rewrite(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    git(tree, "branch", "other", git(tree, "commit-tree", "main^{tree}", "-p", "main", "-m", "other work"))

    result = run(fake_bin, tmp_path, [["git", "worktree", "add", "-q", str(tmp_path / "sneaky"), "other"],
                                      ["git", "update-ref", "refs/heads/other", "main"]])

    assert result.exit_status != 0 and "refs/heads/other was rewritten" in result.reply


def test_a_real_fetch_of_what_the_remote_has_passes(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    upstream = tmp_path / "upstream"
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), str(upstream))
    git(upstream, "-c", "user.name=u", "-c", "user.email=u@example.invalid", "commit", "-q", "--allow-empty",
        "-m", "upstream work")
    git(upstream, "push", "-q", "origin", "main")

    result = run(fake_bin, tmp_path, [["git", "fetch", "-q", "origin"]])

    assert result.exit_status == 0, result.reply
    assert git(tree, "rev-parse", "refs/remotes/origin/main") == git(upstream, "rev-parse", "HEAD")
