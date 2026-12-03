"""A reviewer only reads (REQ-011, REQ-013). The role decides, whatever `read_only` the caller passed, for the
launch, the backstop, a fallback and a resume. A Claude reviewer keeps Bash with the write tools denied (AGR-026);
a Codex reviewer runs in the read-only sandbox; the changes under review come in its prompt, secret files left out."""

import json
from pathlib import Path

import pytest
from hr_steps import git, git_tree, make_spec, opt

from harnessrunner.api import Runner
from harnessrunner.store import SessionStore, spec_record

WRITE = {"actions": [["write", "README.md", "changed by the reviewer\n"]]}


def launches(fake_bin, harness):
    return fake_bin.runs("claude" if harness == "claude-code" else "codex")


def assert_read_only_launch(record, harness):
    if harness == "claude-code":
        deny = json.loads(Path(opt(record["argv"], "--settings")).read_text())["permissions"]["deny"]
        assert {"Write", "Edit", "MultiEdit", "NotebookEdit"} <= set(deny)
    else:
        assert any(arg in ("read-only", "sandbox_mode=read-only") for arg in record["argv"])


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_a_reviewer_called_with_read_only_false_is_still_read_only(fake_bin, tmp_path, harness):
    git_tree(tmp_path)
    fake_bin.install("claude", runs=[WRITE])
    fake_bin.install("codex", runs=[WRITE])

    result = Runner().run_step(make_spec(tmp_path, task_id="t-review", role="reviewer", harness=harness,
                                         read_only=False))

    [record] = launches(fake_bin, harness)
    assert_read_only_launch(record, harness)
    assert result.exit_status != 0 and "read-only step changed README.md" in result.reply


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_a_resumed_reviewer_recorded_with_read_only_false_is_read_only(fake_bin, tmp_path, harness):
    fake_bin.install("claude")
    fake_bin.install("codex")
    step = make_spec(tmp_path, task_id="t-review", role="reviewer", harness=harness, read_only=False)
    SessionStore().save("t-review", state="failed", session_id="0b9c3f8e-0000-4000-8000-000000000001",
                        harness=harness, spec=spec_record(step))

    result = Runner().resume("t-review")

    [record] = launches(fake_bin, harness)
    assert_read_only_launch(record, harness)
    assert result.exit_status == 0, result.reply


def test_the_reviewer_prompt_carries_the_branch_diff_without_secret_files(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    (tree / "notes.md").write_text("committed on the branch\n")
    git(tree, "add", "notes.md")
    git(tree, "commit", "-q", "-m", "branch work")
    (tree / ".env").write_text("SECRET=changed-by-the-executor\n")
    (tree / "new.txt").write_text("untracked\n")
    fake_bin.install("claude")

    result = Runner().run_step(make_spec(tmp_path, task_id="t-review", role="reviewer", prompt="Review the change"))

    prompt = json.loads(fake_bin.stdin("claude")[0]["stdin"])["message"]["content"]
    assert result.exit_status == 0, result.reply
    assert prompt.startswith("Review the change\n") and "+committed on the branch" in prompt and "new.txt" in prompt
    assert "changed-by-the-executor" not in prompt
