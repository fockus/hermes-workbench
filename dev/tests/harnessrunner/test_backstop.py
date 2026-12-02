"""The backstop's snapshot is defensive (REQ-012, REQ-013): it never follows a symlink, never opens a FIFO
or another special file (so it cannot hang Hermes before the step timeout runs), and records a link's
target. Linked worktrees share one ref store: a read-only reviewer is not failed by a commit an executor
makes on its own branch in another worktree at the same time, while the reviewer's own ref changes still fail."""

import os
import threading

from hr_steps import Background, git, git_tree, make_spec, wait_for

from harnessrunner import backstop
from harnessrunner.api import Runner

CI = ("ci/**",)
COMMIT = ["git", "-c", "user.name=hr", "-c", "user.email=hr@example.invalid", "commit", "-q", "--allow-empty", "-m"]


def snapshot_within(tree, seconds: float):
    box = {}
    thread = threading.Thread(target=lambda: box.setdefault("snap", backstop.before(tree, False, CI)), daemon=True)
    thread.start()
    thread.join(seconds)
    return box.get("snap")


def test_a_protected_fifo_is_recorded_without_being_opened(tmp_path):
    tree = tmp_path / "tree"
    (tree / "ci").mkdir(parents=True)
    os.mkfifo(tree / "ci" / "pipe")

    snap = snapshot_within(tree, 5)

    assert snap is not None and snap.hashes["ci/pipe"].startswith("special")
    assert backstop.violations(snap) == []


def test_a_protected_symlink_is_recorded_by_its_target_never_followed(tmp_path):
    tree, outside = tmp_path / "tree", tmp_path / "outside.txt"
    (tree / "ci").mkdir(parents=True)
    outside.write_text("one\n")
    (tree / "ci" / "link").symlink_to(outside)
    snap = snapshot_within(tree, 5)

    outside.write_text("two\n")  # not part of the tree: never read through the link
    unchanged = backstop.violations(snap)
    (tree / "ci" / "link").unlink()
    (tree / "ci" / "link").symlink_to(tmp_path / "elsewhere")
    retargeted = backstop.violations(snap)

    assert snap.hashes["ci/link"] == "link:%s" % outside
    assert unchanged == [] and retargeted == ["protected path ci/link changed"]


def test_a_reviewer_in_a_linked_worktree_passes_while_the_executor_commits_on_its_branch(fake_bin, tmp_path):
    executor = git_tree(tmp_path)  # on run/feature
    review = tmp_path / "review"
    git(executor, "worktree", "add", "-q", "-b", "review/feature", str(review))
    fake_bin.install("claude", runs=[{"silent": 3}])
    bg = Background(Runner().run_step, make_spec(tmp_path, task_id="t-review", cwd=review, read_only=True,
                                                 role="reviewer"))
    assert wait_for(lambda: fake_bin.runs("claude"))

    git(executor, "-c", "user.name=e", "-c", "user.email=e@example.invalid", "commit", "-q", "--allow-empty", "-m", "x")

    result = bg.join(30)
    assert result is not None and result.exit_status == 0, result and result.reply


def test_a_reviewer_in_a_linked_worktree_still_fails_on_its_own_ref_change(fake_bin, tmp_path):
    executor = git_tree(tmp_path)
    review = tmp_path / "review"
    git(executor, "worktree", "add", "-q", "-b", "review/feature", str(review))
    fake_bin.install("claude", runs=[{"actions": [["git", "-C", str(review), "tag", "reviewer-tag"]]}])

    result = Runner().run_step(make_spec(tmp_path, task_id="t-review", cwd=review, read_only=True, role="reviewer"))

    assert result.exit_status != 0 and "refs/tags/reviewer-tag" in result.reply


def test_a_protected_directory_link_is_recorded_and_its_retarget_reported(tmp_path):
    tree = tmp_path / "tree"
    (tree / "ci").mkdir(parents=True)
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    (tree / "ci" / "dir").symlink_to(tmp_path / "one")
    snap = snapshot_within(tree, 5)

    (tree / "ci" / "dir").unlink()
    (tree / "ci" / "dir").symlink_to(tmp_path / "two")

    assert snap.hashes["ci/dir"] == "link:%s" % (tmp_path / "one")
    assert backstop.violations(snap) == ["protected path ci/dir changed"]


def test_a_protected_special_node_replaced_by_one_of_the_same_type_is_reported(tmp_path):
    tree = tmp_path / "tree"
    (tree / "ci").mkdir(parents=True)
    os.mkfifo(tree / "ci" / "pipe")
    snap = snapshot_within(tree, 5)

    (tree / "ci" / "pipe").unlink()
    os.mkfifo(tree / "ci" / "pipe")

    assert backstop.violations(snap) == ["protected path ci/pipe changed"]


def linked(tmp_path):
    """The main checkout holds `main`; the step runs in a linked worktree on its own branch."""
    main = git_tree(tmp_path)
    git(main, "checkout", "-q", "main")
    step = tmp_path / "step"
    git(main, "worktree", "add", "-q", "-b", "step/feature", str(step))
    return main, step


def test_main_moved_from_a_linked_worktree_is_reported(fake_bin, tmp_path):
    main, step = linked(tmp_path)
    fake_bin.install("claude", runs=[{"actions": [[*COMMIT, "work"], ["git", "update-ref", "refs/heads/main", "HEAD"]]}])

    result = Runner().run_step(make_spec(tmp_path, task_id="t-exec", cwd=step))

    assert result.exit_status != 0 and "refs/heads/main moved" in result.reply


def test_an_unmoved_branch_whose_checkout_moves_between_worktrees_is_no_change(fake_bin, tmp_path):
    main, step = linked(tmp_path)
    git(main, "branch", "other")
    fake_bin.install("claude", runs=[{"silent": 3}])
    bg = Background(Runner().run_step, make_spec(tmp_path, task_id="t-review", cwd=step, role="reviewer"))
    assert wait_for(lambda: fake_bin.runs("claude"))

    git(main, "checkout", "-q", "other")  # `main` leaves the other worktree, `other` enters it; no ref moves

    result = bg.join(30)
    assert result is not None and result.exit_status == 0, result and result.reply
