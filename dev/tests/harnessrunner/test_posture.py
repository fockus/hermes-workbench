"""The trusted-workstation posture (AGR-022/023/026): a step runs as the user like a normal Claude Code session —
the user's HOME, git config, credentials and SSH agent — while the accident guards stay (push refused, main and
protected paths compared, read-only enforced). A reviewer has Bash with the write tools denied; Codex has network
unless a step turns it off."""

import json
from pathlib import Path

import pytest
from hr_steps import codex_config, git, git_tree, make_spec, opt

from harnessrunner import hostgit, tools
from harnessrunner.api import Runner, StepResult
from harnessrunner.store import SessionStore, spec_record

SECRET = "sk-ant-api03-POSTURESECRETPOSTURESECRET000000"


def test_a_step_runs_with_the_users_home_git_config_and_ssh_agent(fake_bin, tmp_path, isolated_home, monkeypatch):
    git_tree(tmp_path)
    monkeypatch.setenv("SSH_AUTH_SOCK", str(tmp_path / "agent.sock"))
    (isolated_home / ".gitconfig").write_text("[credential]\n\thelper = store\n")
    fake_bin.install("claude", runs=[{"actions": [["sh", "-c", "git config --get credential.helper"]]}])

    result = Runner().run_step(make_spec(tmp_path))

    [run], [helper] = fake_bin.runs("claude"), fake_bin.actions("claude")
    assert result.exit_status == 0, result.reply
    assert run["env"]["HOME"] == str(isolated_home) and run["env"]["SSH_AUTH_SOCK"] == str(tmp_path / "agent.sock")
    assert helper["out"].strip() == "store" and "GIT_CONFIG_GLOBAL" not in run["env"]


def test_an_untracked_env_file_does_not_refuse_the_step(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    (tree / ".env.local").write_text("TOKEN=local\n")
    fake_bin.install("claude")

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status == 0, result.reply
    assert len(fake_bin.runs("claude")) == 1


def test_a_claude_reviewer_has_bash_with_the_write_tools_denied_and_the_diff_in_its_prompt(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    (tree / "README.md").write_text("project\nchanged\n")
    fake_bin.install("claude")

    result = Runner().run_step(make_spec(tmp_path, role="reviewer", read_only=True, prompt="Review the change"))

    [run] = fake_bin.runs("claude")
    deny = json.loads(Path(opt(run["argv"], "--settings")).read_text())["permissions"]["deny"]
    prompt = json.loads(fake_bin.stdin("claude")[0]["stdin"])["message"]["content"]
    assert result.exit_status == 0, result.reply
    assert "--restricted" not in run["argv"] and opt(run["argv"], "--tools") is None
    assert opt(run["argv"], "--permission-mode") == "bypassPermissions" and "Bash" not in deny
    assert {"Write", "Edit", "MultiEdit", "NotebookEdit"} <= set(deny)
    assert prompt.startswith("Review the change\n") and "+changed" in prompt


@pytest.mark.parametrize("network, want", [(None, "true"), (True, "true"), (False, "false")])
def test_codex_has_network_unless_the_step_turns_it_off(fake_bin, tmp_path, network, want):
    git_tree(tmp_path)
    fake_bin.install("codex")

    Runner().run_step(make_spec(tmp_path, harness="codex", network=network))

    [run] = fake_bin.runs("codex")
    assert codex_config(run["argv"])["sandbox_workspace_write.network_access"] == want


@pytest.mark.parametrize("state", ["starting", "running"])
def test_a_record_without_a_process_group_does_not_refuse_the_next_run(fake_bin, tmp_path, state):
    fake_bin.install("claude")
    step = make_spec(tmp_path)
    SessionStore().save("t-step", state=state, generation="g1", pgid=None, spec=spec_record(step))

    result = Runner().run_step(step)

    assert result.exit_status == 0, result.reply
    assert SessionStore().load("t-step")["state"] == "done"


def test_a_writer_that_moves_a_remote_tracking_ref_is_not_failed(fake_bin, tmp_path):
    tree = git_tree(tmp_path)
    git(tree, "fetch", "-q", "origin")
    fake_bin.install("claude", runs=[{"actions": [["git", "commit", "-q", "--allow-empty", "-m", "x"],
                                                  ["git", "update-ref", "refs/remotes/origin/main", "HEAD"]]}])

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status == 0, result.reply


def test_harness_resume_masks_secrets_in_the_structured_result(monkeypatch, tmp_path):
    result = StepResult(reply="ok", step_file=tmp_path / "s.md", session_id="s", harness="codex", model="m",
                        effort=None, auth_method="chatgpt", structured={"notes": [SECRET], "key": SECRET},
                        schema_errors=("bad value %s" % SECRET,), tokens=1, fallback_used=None, exit_status=0)
    monkeypatch.setattr(tools, "_runner", lambda: type("R", (), {"resume": lambda self, task: result})())

    out = tools.harness_resume({"task_id": "t-step"})

    assert SECRET not in out and json.loads(out)["structured"]["notes"] != [SECRET]


def test_harness_resume_masks_a_value_by_its_secret_field_name(monkeypatch, tmp_path):
    value = "Zq7xYv3pLm9TfR2wKs8dHj4"  # synthetic, opaque: only its key marks it as a secret
    result = StepResult(reply="ok", step_file=tmp_path / "s.md", session_id="s", harness="codex", model="m",
                        effort=None, auth_method="chatgpt", structured={"DB_PASSWORD": value}, schema_errors=(),
                        tokens=1, fallback_used=None, exit_status=0)
    monkeypatch.setattr(tools, "_runner", lambda: type("R", (), {"resume": lambda self, task: result})())

    out = json.loads(tools.harness_resume({"task_id": "t-step"}))

    assert value[:8] not in json.dumps(out) and set(out["structured"]) == {"DB_PASSWORD"}
    assert out["step_file"] == str(tmp_path / "s.md") and out["tokens"] == 1



def test_a_git_that_cannot_run_fails_the_step_before_any_harness_starts(fake_bin, tmp_path, monkeypatch):
    git_tree(tmp_path)
    fake_bin.install("claude")
    monkeypatch.setattr(hostgit, "HOST_GIT", None)

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status != 0 and "no git" in result.reply
    assert fake_bin.runs("claude") == []
