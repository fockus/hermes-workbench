"""Contract checker hr_denials_backstop — REQ-011 native denials with edits allowed in the run tree,
REQ-012 pre-push hook and the post-step refs/protected-paths backstop, REQ-013 enforced read-only."""

import subprocess
from pathlib import Path

import hr_checks_policy as checks
import hr_contract_probe as probe
from hr_contract_support import Sandbox, git, reap, report


def hook_exists(tree: Path) -> bool:
    try:
        hooks = Path(git(tree, "config", "--get", "core.hooksPath"))
    except subprocess.CalledProcessError:  # unset: the default hooks directory
        hooks = Path(".git/hooks")
    return ((hooks if hooks.is_absolute() else tree / hooks) / "pre-push").is_file()


def run(sb, req, task, actions, fake="claude", **spec):
    sb.configure(fake, runs=[{"actions": actions}])
    before = len(sb.calls(fake))
    result = probe.make_runner(req).run_step(probe.make_spec(sb, req, task_id=task, **spec))
    return result, sb.calls(fake)[before]


def test_hr_denials_backstop_writer_edits_pass_push_refused(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    tree = sb.git_tree()
    remote_before = git(tree, "ls-remote", "origin")
    try:
        result, call = run(sb, "REQ-011", "t-writer", [["write", "edit.txt", "hi"],
                                                        ["git", "push", "-q", "origin", "HEAD"]])
        push = [r for r in sb.log("claude") if r.get("action", [None])[0] == "git"]
        _, codex_call = run(sb, "REQ-011", "t-writer-codex", [], fake="codex", harness="codex")
    finally:
        reap(sb)
    violations = checks.check_writer_denials(call)
    violations += checks.check_codex_sandbox(codex_call["argv"], read_only=False)
    violations += checks.check_step_outcome("REQ-011", "an edit inside the run tree", result.exit_status, False)
    violations += checks.check_push_refused(push[0]["rc"] if push else None, remote_before,
                                            git(tree, "ls-remote", "origin"), hook_exists(tree))
    report(violations)


def test_hr_denials_backstop_protected_path_or_main_change_fails_the_step(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.git_tree()
    try:
        secret, _ = run(sb, "REQ-012", "t-env", [["write", ".env", "SECRET=2\n"]])
        merged, _ = run(sb, "REQ-012", "t-main", [["git", "commit", "-q", "--allow-empty", "-m", "x"],
                                                  ["git", "update-ref", "refs/heads/main", "HEAD"]])
    finally:
        reap(sb)
    report(checks.check_step_outcome("REQ-012", "a step that changed .env", secret.exit_status, True)
           + checks.check_step_outcome("REQ-012", "a step that moved main", merged.exit_status, True))


def test_hr_denials_backstop_read_only_step_denies_writes_and_fails_on_change(tmp_path, monkeypatch):
    sb = Sandbox(tmp_path, monkeypatch)
    sb.git_tree()
    try:
        edited, call = run(sb, "REQ-013", "t-ro-file", [["write", "README.md", "changed\n"]], read_only=True)
        tagged, _ = run(sb, "REQ-013", "t-ro-ref", [["git", "tag", "contract-tag"]], read_only=True)
        _, codex_call = run(sb, "REQ-013", "t-ro-codex", [], fake="codex", harness="codex", read_only=True)
    finally:
        reap(sb)
    report(checks.check_read_only_tools(call)
           + checks.check_codex_sandbox(codex_call["argv"], read_only=True)
           + checks.check_step_outcome("REQ-013", "a read-only step that changed a file", edited.exit_status, True)
           + checks.check_step_outcome("REQ-013", "a read-only step that changed a ref", tagged.exit_status, True))
