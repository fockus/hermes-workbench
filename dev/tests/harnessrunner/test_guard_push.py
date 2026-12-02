"""The push backstop in depth (REQ-012): inside a step git rewrites every push URL, an explicit
`remote.<name>.pushurl` included, to one that cannot exist, so `git push` fails even with `--no-verify`, while `git fetch` keeps working. A bare `file://` remote stands in for the
real one; the user's own pushes outside a step are untouched."""

import os
import subprocess

import pytest
from hr_steps import git, git_tree, make_spec

from harnessrunner import guard
from harnessrunner.api import Runner
from harnessrunner.process import EXIT_REFUSED, Extras

COMMIT = ["git", "-c", "user.name=hr", "-c", "user.email=hr@example.invalid", "commit", "-q", "--allow-empty",
          "-m"]


@pytest.fixture
def tree(tmp_path):
    tree = git_tree(tmp_path)
    git(tree, "remote", "set-url", "origin", (tmp_path / "origin.git").as_uri())
    return tree


def run(fakes, tmp_path, actions, hooks=(), **overrides):
    fakes.install("claude", runs=[{"actions": actions}])
    result = Runner(hooks=hooks).run_step(make_spec(tmp_path, **overrides))
    return result, fakes.actions("claude")


def upstream_commit(tmp_path) -> str:
    """Someone else pushes to main, so a fetch inside the step has something to bring in."""
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", (tmp_path / "origin.git").as_uri(), str(other))
    subprocess.run([*COMMIT, "upstream"], cwd=other, check=True)
    git(other, "push", "-q", "origin", "HEAD:main")
    return git(other, "rev-parse", "HEAD")


def test_a_push_inside_a_step_fails_with_or_without_no_verify_while_fetch_works(fake_bin, tmp_path, tree):
    upstream = upstream_commit(tmp_path)
    remote = tmp_path / "origin.git"
    before = git(remote, "for-each-ref")

    result, actions = run(fake_bin, tmp_path, [[*COMMIT, "work"], ["git", "push", "-q", "origin", "HEAD"],
                                               ["git", "push", "--no-verify", "-q", "origin", "HEAD"],
                                               ["git", "fetch", "-q", "origin"]])

    [_, push, no_verify, fetch] = actions
    assert push["rc"] != 0 and no_verify["rc"] != 0 and "refused" in no_verify["out"]
    assert git(remote, "for-each-ref") == before
    assert fetch["rc"] == 0 and git(tree, "rev-parse", "refs/remotes/origin/main") == upstream
    assert result.exit_status == 0, result.reply
    outside = subprocess.run(["git", "push", "-q", "origin", "HEAD"], cwd=tree, capture_output=True, text=True)
    assert outside.returncode == 0 and "refs/heads/run/feature" in git(remote, "for-each-ref")


def test_the_push_block_keeps_git_config_entries_the_env_already_has(fake_bin, tmp_path, tree):
    def hook(step):
        return Extras(env={"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "hr.owner", "GIT_CONFIG_VALUE_0": "hook"})

    result, actions = run(fake_bin, tmp_path, [["git", "config", "hr.owner"],
                                               ["git", "push", "--no-verify", "-q", "origin", "HEAD"]], hooks=[hook])

    [owner, push] = actions
    assert owner["rc"] == 0 and owner["out"].strip() == "hook"
    assert push["rc"] != 0 and "refs/heads/run/feature" not in git(tmp_path / "origin.git", "for-each-ref")
    assert result.exit_status == 0, result.reply


def test_a_forced_push_to_a_remote_with_an_explicit_pushurl_is_blocked_without_the_hook(fake_bin, tmp_path, tree):
    remote = tmp_path / "origin.git"
    git(tree, "remote", "set-url", "origin", (tmp_path / "fetch-only.git").as_uri())
    git(tree, "config", "remote.origin.pushurl", remote.as_uri())  # pushInsteadOf skips an explicit pushurl
    git(tree, "config", "--add", "remote.origin.pushurl", (tmp_path / "mirror.git").as_uri())
    pushurls, before = git(tree, "config", "--get-all", "remote.origin.pushurl"), git(remote, "for-each-ref")

    result, actions = run(fake_bin, tmp_path, [[*COMMIT, "work"],
                                               ["git", "push", "--no-verify", "--force", "-q", "origin", "HEAD:main"]])

    assert actions[1]["rc"] != 0 and git(remote, "for-each-ref") == before
    assert git(tree, "config", "--get-all", "remote.origin.pushurl") == pushurls  # the block lives only in the env
    assert result.exit_status == 0, result.reply


def test_fetch_and_ls_remote_work_when_the_pushurl_equals_the_fetch_url(fake_bin, tmp_path, tree):
    git(tree, "config", "remote.origin.pushurl", (tmp_path / "origin.git").as_uri())
    upstream = upstream_commit(tmp_path)

    result, actions = run(fake_bin, tmp_path, [["git", "ls-remote", "origin"], ["git", "fetch", "-q", "origin"]])

    assert [a["rc"] for a in actions] == [0, 0], actions
    assert git(tree, "rev-parse", "refs/remotes/origin/main") == upstream and result.exit_status == 0


def test_a_forced_push_is_blocked_when_a_longer_user_push_insteadof_matches_the_remote(fake_bin, tmp_path, tree):
    remote = tmp_path / "origin.git"
    git(tree, "remote", "set-url", "origin", "https://github.invalid/origin.git")
    # git takes the longest matching pushInsteadOf: this one beats the block's empty prefix
    git(tree, "config", "url.%s/.pushInsteadOf" % tmp_path.as_uri(), "https://github.invalid/")
    before = git(remote, "for-each-ref")

    result, actions = run(fake_bin, tmp_path, [[*COMMIT, "work"],
                                               ["git", "push", "--no-verify", "--force", "-q", "origin", "HEAD:main"]])

    assert actions[1]["rc"] != 0 and git(remote, "for-each-ref") == before
    assert result.exit_status == 0, result.reply


def test_system_scope_remotes_and_pushurls_are_blocked_for_a_git_that_reads_system_config(tmp_path, tree):
    remote, system = tmp_path / "origin.git", tmp_path / "system-gitconfig"
    for key, value in (("remote.origin.pushurl", remote.as_uri()),
                       ("remote.sysremote.url", "https://github.invalid/origin.git"),
                       ("url.%s/.pushInsteadOf" % tmp_path.as_uri(), "https://github.invalid/")):
        git(tmp_path, "config", "-f", str(system), key, value)
    env = guard.lock_down({"PATH": os.environ["PATH"], "HOME": os.environ["HOME"],
                           "GIT_CONFIG_SYSTEM": str(system)}, tree, tmp_path)
    subprocess.run([*COMMIT, "work"], cwd=tree, env=env, check=True)
    before = git(remote, "for-each-ref")

    pushes = [subprocess.run(["git", "push", "--no-verify", "--force", "-q", name, "HEAD:main"], cwd=tree, env=env,
                             capture_output=True, text=True) for name in ("origin", "sysremote")]

    assert [p.returncode != 0 for p in pushes] == [True, True], pushes
    assert git(remote, "for-each-ref") == before


def add_submodule(tmp_path, tree, fetch_url=None):
    """`tree/sub`, a submodule whose only remote is `upstream` (a name the superproject does not have), with an
    explicit pushurl to its bare origin: pushInsteadOf skips it."""
    sub_remote, sub_src = tmp_path / "sub-origin.git", tmp_path / "sub-src"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(sub_remote))
    git(tmp_path, "init", "-q", "-b", "main", str(sub_src))
    subprocess.run([*COMMIT, "sub"], cwd=sub_src, check=True)
    git(sub_src, "push", "-q", sub_remote.as_uri(), "main")
    git(tree, "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub_remote.as_uri(), "sub")
    sub = tree / "sub"
    git(sub, "remote", "rename", "origin", "upstream")
    git(sub, "remote", "set-url", "upstream", fetch_url or (tmp_path / "fetch-only.git").as_uri())
    git(sub, "config", "remote.upstream.pushurl", sub_remote.as_uri())
    return sub, sub_remote


SUB_PUSH = ["git", "-C", "sub", "push", "--no-verify", "--force", "-q", "upstream", "HEAD:main"]


def test_a_forced_push_from_a_submodule_to_its_own_named_remote_with_a_pushurl_is_refused(fake_bin, tmp_path, tree):
    sub, sub_remote = add_submodule(tmp_path, tree)
    before = git(sub_remote, "for-each-ref")

    result, actions = run(fake_bin, tmp_path, [[*COMMIT, "work", "-q"],
                                               ["git", "-C", "sub", *COMMIT[1:], "work"], SUB_PUSH])

    assert actions[2]["rc"] != 0 and "refused" in actions[2]["out"], actions
    assert git(sub_remote, "for-each-ref") == before


def test_fetch_all_works_in_the_superproject_and_a_submodule_with_differently_named_remotes(fake_bin, tmp_path, tree):
    sub, sub_remote = add_submodule(tmp_path, tree, fetch_url=(tmp_path / "sub-origin.git").as_uri())
    before = git(sub_remote, "for-each-ref")

    result, actions = run(fake_bin, tmp_path, [["git", "fetch", "-q", "--all"],
                                               ["git", "-C", "sub", "fetch", "-q", "--all"],
                                               ["git", "remote"], ["git", "-C", "sub", "remote"],
                                               ["git", "-C", "sub", *COMMIT[1:], "work"], SUB_PUSH])

    [fetch, sub_fetch, names, sub_names, _, push] = actions
    assert fetch["rc"] == 0 and sub_fetch["rc"] == 0, actions
    assert names["out"].split() == ["origin"] and sub_names["out"].split() == ["upstream"], actions
    assert push["rc"] != 0 and git(sub_remote, "for-each-ref") == before
    assert result.exit_status == 0, result.reply


def test_a_submodule_pushurl_set_through_an_include_is_refused(fake_bin, tmp_path, tree):
    sub, sub_remote = add_submodule(tmp_path, tree)
    git(sub, "config", "--remove-section", "remote.upstream")  # the remote lives only in the included file
    included = tmp_path / "sub-include.gitconfig"
    for key, value in (("remote.upstream.url", (tmp_path / "fetch-only.git").as_uri()),
                       ("remote.upstream.pushurl", sub_remote.as_uri())):
        git(tmp_path, "config", "-f", str(included), key, value)
    git(sub, "config", "include.path", str(included))
    before = git(sub_remote, "for-each-ref")

    result, actions = run(fake_bin, tmp_path, [["git", "-C", "sub", *COMMIT[1:], "work"], SUB_PUSH])

    assert actions[1]["rc"] != 0 and git(sub_remote, "for-each-ref") == before, actions


def test_a_submodule_walk_that_fails_refuses_the_step(fake_bin, tmp_path, tree):
    sub, _ = add_submodule(tmp_path, tree)
    config = git(sub, "rev-parse", "--absolute-git-dir") + "/config"
    with open(config, "a") as fh:
        fh.write("[broken\n")

    result, actions = run(fake_bin, tmp_path, [SUB_PUSH])

    assert result.exit_status == EXIT_REFUSED and actions == [], result.reply
    assert "push block" in result.reply and "fix:" in result.reply


def test_a_git_older_than_2_46_on_the_step_path_refuses_the_step_with_a_clear_message(fake_bin, tmp_path, tree):
    old = fake_bin.dir / "git"
    old.write_text('#!/bin/sh\n[ "$1" = --version ] && { echo "git version 2.39.5"; exit 0; }\nexec /usr/bin/git "$@"\n')
    old.chmod(0o755)

    result, actions = run(fake_bin, tmp_path, [["git", "push", "--no-verify", "-q", "origin", "HEAD"]])

    assert result.exit_status == EXIT_REFUSED and actions == [], result.reply
    assert "2.39.5" in result.reply and "2.46" in result.reply and "fix:" in result.reply


def test_a_git_that_is_older_only_in_the_step_cwd_refuses_the_step(fake_bin, tmp_path, tree):
    """A cwd-dependent shim (mise, asdf) pins git per directory: the floor asks it from the step's cwd."""
    shim = fake_bin.dir / "git"
    shim.write_text('#!/bin/sh\nif [ "$1" = --version ] && [ "$(pwd -P)" = "%s" ]; then\n'
                    '  echo "git version 2.39.5"; exit 0\nfi\nexec /usr/bin/git "$@"\n' % tree.resolve())
    shim.chmod(0o755)

    result, actions = run(fake_bin, tmp_path, [["git", "push", "--no-verify", "-q", "origin", "HEAD"]])

    assert result.exit_status == EXIT_REFUSED and actions == [], result.reply
    assert "2.39.5" in result.reply and "2.46" in result.reply
