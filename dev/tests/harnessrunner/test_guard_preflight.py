"""What a step may see and run before it starts (REQ-011, REQ-013, NFR-002).

Secret files never refuse a start (the Read deny is the accident guard, AGR-022); a locally edited tracked secret
and non-secret protected paths stay write-protected only. A Claude reviewer has Bash with the write tools denied; a
broken pipeline.yaml fails the step before any harness starts instead of dropping its protections."""

import json
import os

import pytest
from hr_steps import Background, git_tree, make_spec, opt

from harnessrunner.api import Runner
from harnessrunner.process import EXIT_REFUSED

def run(fake_bin, tmp_path, **overrides):
    fake_bin.install("claude")
    fake_bin.install("codex")
    return Runner().run_step(make_spec(tmp_path, **overrides))


def test_a_tracked_secret_even_edited_and_a_non_secret_protected_path_do_not_refuse(fake_bin, tmp_path):
    tree = git_tree(tmp_path)  # tracks .env
    (tree / ".env").write_text("SECRET=2\n")  # what an earlier, failed step left
    (tree / "ci").mkdir()
    (tree / "ci" / "deploy.yml").write_text("steps: []\n")
    (tmp_path / ".memory-bank").mkdir()
    (tmp_path / ".memory-bank" / "pipeline.yaml").write_text('protected_paths: ["ci/**"]\n')

    result = run(fake_bin, tmp_path)

    assert result.exit_status == 0, result.reply


def settings(record) -> dict:
    return json.loads(open(opt(record["argv"], "--settings")).read())["permissions"]


def test_a_claude_reviewer_has_its_write_tools_denied_and_a_writer_keeps_its_rights(fake_bin, tmp_path):
    run(fake_bin, tmp_path, task_id="t-review", read_only=True, role="reviewer")
    run(fake_bin, tmp_path, task_id="t-write")

    reviewer, writer = fake_bin.runs("claude")
    rules = settings(reviewer)
    assert opt(reviewer["argv"], "--permission-mode") == "bypassPermissions" and "Bash" not in rules["deny"]
    assert {"Write", "Edit", "MultiEdit", "NotebookEdit"} <= set(rules["deny"])
    assert opt(writer["argv"], "--permission-mode") == "bypassPermissions" and "Write" not in settings(writer)["deny"]


def test_a_codex_reviewer_always_runs_in_the_read_only_sandbox(fake_bin, tmp_path):
    run(fake_bin, tmp_path, harness="codex", read_only=True, role="reviewer")

    [record] = fake_bin.runs("codex")
    assert opt(record["argv"], "-s") == "read-only"


@pytest.mark.parametrize("text", ["protected_paths: [ci/**\n", "protected_paths: ci/**\n",
                                  "protected_paths: [ci/**, 3]\n", "- just\n- a list\n"],
                         ids=["bad-yaml", "scalar", "not-strings", "not-a-mapping"])
def test_a_broken_pipeline_policy_fails_the_step_before_any_harness_starts(fake_bin, tmp_path, text):
    (tmp_path / ".memory-bank").mkdir()
    (tmp_path / ".memory-bank" / "pipeline.yaml").write_text(text)

    result = run(fake_bin, tmp_path)

    assert result.exit_status == EXIT_REFUSED and "pipeline.yaml" in result.reply and "fix:" in result.reply
    assert fake_bin.runs("claude") == []


@pytest.mark.parametrize("text", [None, "review_rubric: {}\n"], ids=["absent", "no-protected-paths"])
def test_an_absent_policy_keeps_the_secret_defaults_and_the_step_runs(fake_bin, tmp_path, text):
    (tmp_path / ".memory-bank").mkdir()
    if text is not None:
        (tmp_path / ".memory-bank" / "pipeline.yaml").write_text(text)

    result = run(fake_bin, tmp_path)

    assert result.exit_status == 0, result.reply


def policy_dir(tmp_path):
    (tmp_path / ".memory-bank").mkdir(exist_ok=True)
    return tmp_path / ".memory-bank" / "pipeline.yaml"


@pytest.mark.parametrize("make", [
    lambda p: p.write_text("protected_paths: false\n"),
    lambda p: p.write_text("protected_paths: 0\n"),
    lambda p: p.write_text("protected_paths: {}\n"),
    lambda p: p.write_text("protected_paths: ''\n"),
    lambda p: p.write_text("protected_paths: null\n"),
    lambda p: p.write_bytes(b"protected_paths: [\xff\xfe]\n"),
    lambda p: p.symlink_to(p.parent / "missing.yaml"),
    lambda p: os.mkfifo(p),
    lambda p: p.mkdir(),
    lambda p: p.write_text("protected_paths: [ci/**]\n#%s\nprotected_paths: []\n" % ("x" * (1 << 20))),
    lambda p: p.write_text("protected_paths: [ci/**]\nwhen: 2001-02-30\n"),
], ids=["false", "zero", "mapping", "empty-string", "null", "bad-encoding", "dangling-link", "fifo", "directory",
        "over-the-limit", "yaml-value-error"])
def test_a_falsey_unreadable_or_special_policy_refuses_the_step_without_blocking(fake_bin, tmp_path, make):
    make(policy_dir(tmp_path))

    result = Background(run, fake_bin, tmp_path).join(15)

    assert result is not None, "the policy read blocked"
    assert result.exit_status == EXIT_REFUSED and "pipeline.yaml" in result.reply and "fix:" in result.reply
    assert fake_bin.runs("claude") == []
