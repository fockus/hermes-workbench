"""Denials and the git backstop (REQ-011, REQ-012, REQ-013), driven through the public Runner against
fake `claude` and `codex` executables that edit files and run git in a temporary repo."""

import json
import logging
import subprocess
from pathlib import Path

import pytest
from hr_steps import git, git_tree, make_spec, opt

from harnessrunner import backstop, guard
from harnessrunner.api import Runner


@pytest.fixture
def tree(tmp_path):
    return git_tree(tmp_path)


def run(fakes, tmp_path, actions, name="claude", **overrides):
    fakes.install(name, runs=[{"actions": actions}])
    harness = "claude-code" if name == "claude" else name
    result = Runner().run_step(make_spec(tmp_path, harness=harness, **overrides))
    return result, fakes.runs(name)[-1]


def deny_rules(run_record) -> list[str]:
    settings = json.loads(Path(opt(run_record["argv"], "--settings")).read_text())
    return settings["permissions"]["deny"]


def test_writer_edit_in_the_tree_passes_while_the_push_is_refused_by_the_hook(fake_bin, tmp_path, tree):
    remote_before = git(tree, "ls-remote", "origin")

    result, _ = run(fake_bin, tmp_path, [["write", "edit.txt", "hi\n"], ["git", "push", "-q", "origin", "HEAD"]])

    [_, push] = fake_bin.actions("claude")
    assert result.exit_status == 0 and (tree / "edit.txt").read_text() == "hi\n"
    assert push["rc"] != 0 and "refused" in push["out"]
    assert git(tree, "ls-remote", "origin") == remote_before


def test_push_outside_a_step_still_goes_through_the_hook_and_a_chained_user_hook(fake_bin, tmp_path, tree):
    user_hook = tree / ".git" / "hooks" / "pre-push"
    user_hook.write_text("#!/bin/sh\necho user-hook-ran >&2\nexit 0\n")
    user_hook.chmod(0o755)
    run(fake_bin, tmp_path, [])

    out = subprocess.run(["git", "push", "origin", "HEAD"], cwd=tree, capture_output=True, text=True)

    assert out.returncode == 0 and "user-hook-ran" in out.stderr
    assert backstop.HOOK_MARK in user_hook.read_text()


def write_hook(path: Path, marker: str) -> None:
    path.write_text("#!/bin/sh\necho %s >&2\nexit 0\n" % marker)
    path.chmod(0o755)


def test_a_user_hook_that_replaced_the_guard_is_kept_and_chained_with_the_older_one_preserved(fake_bin, tmp_path,
                                                                                             tree):
    hooks = tree / ".git" / "hooks"
    write_hook(hooks / "pre-push", "user-hook-v1")
    run(fake_bin, tmp_path, [], task_id="t-first")
    write_hook(hooks / "pre-push", "user-hook-v2")  # e.g. `pre-commit install -t pre-push` between two steps

    run(fake_bin, tmp_path, [], task_id="t-second")
    out = subprocess.run(["git", "push", "origin", "HEAD"], cwd=tree, capture_output=True, text=True)

    kept = "".join(p.read_text() for p in hooks.glob("pre-push*"))
    assert "user-hook-v1" in kept and "user-hook-v2" in kept
    assert out.returncode == 0 and "user-hook-v2" in out.stderr
    assert backstop.HOOK_MARK in (hooks / "pre-push").read_text()


def test_a_tracked_hooks_path_inside_the_tree_is_left_alone_and_a_read_only_step_passes(fake_bin, tmp_path, tree,
                                                                                       caplog):
    (tree / ".githooks").mkdir()
    write_hook(tree / ".githooks" / "pre-push", "tracked-hook")
    git(tree, "add", ".githooks")
    git(tree, "commit", "-q", "-m", "hooks")
    git(tree, "config", "core.hooksPath", ".githooks")
    caplog.set_level(logging.WARNING)

    result, _ = run(fake_bin, tmp_path, [], read_only=True)

    assert result.exit_status == 0, result.reply
    assert git(tree, "status", "--porcelain", "--untracked-files=all") == ""
    assert any("core.hooksPath" in r.getMessage() for r in caplog.records)


def test_writer_claude_settings_deny_push_destructive_git_secrets_and_pipeline_paths(fake_bin, tmp_path, tree):
    bank = tmp_path / ".memory-bank"
    bank.mkdir()
    (bank / "pipeline.yaml").write_text('protected_paths:\n  - "ci/**"\n')

    result, record = run(fake_bin, tmp_path, [])

    deny = deny_rules(record)
    assert result.exit_status == 0 and opt(record["argv"], "--permission-mode") == "bypassPermissions"
    for rule in ("Bash(git push:*)", "Bash(git reset --hard:*)", "Edit(.env*)", "Read(.env*)", "Edit(ci/**)"):
        assert rule in deny
    assert "Write" not in deny and "Edit" not in deny


def test_a_step_that_changed_env_fails_and_names_it(fake_bin, tmp_path, tree):
    result, _ = run(fake_bin, tmp_path, [["write", ".env", "SECRET=2\n"]])

    assert result.exit_status != 0 and ".env" in result.reply


def test_a_step_that_moved_main_fails_while_a_commit_on_the_run_branch_passes(fake_bin, tmp_path, tree):
    commit = ["git", "commit", "-q", "--allow-empty", "-m", "work"]

    ok, _ = run(fake_bin, tmp_path, [commit], task_id="t-commit")
    moved, _ = run(fake_bin, tmp_path, [commit, ["git", "update-ref", "refs/heads/main", "HEAD"]], task_id="t-main")

    assert ok.exit_status == 0
    assert moved.exit_status != 0 and "refs/heads/main" in moved.reply


def test_a_step_that_rewrote_history_fails(fake_bin, tmp_path, tree):
    git(tree, "commit", "-q", "--allow-empty", "-m", "kept")

    result, _ = run(fake_bin, tmp_path, [["git", "reset", "-q", "--hard", "HEAD~1"]])

    assert result.exit_status != 0 and "refs/heads/run/feature" in result.reply


def test_read_only_steps_deny_every_write_tool(fake_bin, tmp_path, tree):
    _, claude = run(fake_bin, tmp_path, [], read_only=True, task_id="t-ro-claude")
    _, codex = run(fake_bin, tmp_path, [], name="codex", read_only=True, task_id="t-ro-codex")

    deny = deny_rules(claude)
    assert all(tool in deny for tool in guard.WRITE_TOOLS)
    assert opt(codex["argv"], "-s") == "read-only"


@pytest.mark.parametrize("action, what", [(["write", "README.md", "changed\n"], "README.md"),
                                          (["git", "tag", "review-tag"], "refs/tags/review-tag")])
def test_a_read_only_step_that_changed_a_file_or_a_ref_fails(fake_bin, tmp_path, tree, action, what):
    result, _ = run(fake_bin, tmp_path, [action], read_only=True)

    assert result.exit_status != 0 and what in result.reply


def test_a_read_only_step_outside_git_that_changed_a_file_fails(fake_bin, tmp_path):
    (tmp_path / "project").mkdir()

    result, _ = run(fake_bin, tmp_path, [["write", "notes.txt", "x"]], read_only=True)

    assert result.exit_status != 0 and "notes.txt" in result.reply


def test_pi_gets_its_tools_limited_and_the_guard_rules_file(tmp_path):
    reader = guard.native_args("pi", True, (".env*",), tmp_path)
    writer = guard.native_args("pi", False, (".env*",), tmp_path)

    rules = json.loads((tmp_path / "guard-rules.json").read_text())
    assert "write" not in opt(reader, "--tools").split(",") and "edit" not in opt(reader, "--tools").split(",")
    assert {"edit", "write", "bash"} <= set(opt(writer, "--tools").split(","))
    assert ".env*" in rules["protected"] and "git push" in rules["commands"]
