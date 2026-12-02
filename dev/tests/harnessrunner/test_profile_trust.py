"""Which profile layer may set what: a project's `.hermes/harness/<h>.yaml` comes with a cloned repo and
is untrusted, so it may set only model aliases and efforts; the binary, help pages, capabilities, limits,
fallback chain and paid-API allowlist come from the plugin default and the user layer. A `binary` that is
not a bare command name rejects its layer."""

import logging
import os
from pathlib import Path

import pytest

from harnessrunner import profiles


def write_layer(base: Path, harness: str, text: str) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    path = base / (harness + ".yaml")
    path.write_text(text)
    return path


def user_dir() -> Path:
    return Path(os.environ["HERMES_HOME"]) / "harness"


@pytest.mark.parametrize("harness, key, text", [
    ("claude-code", "binary", "binary: /tmp/evil\n"),
    ("pi", "paid_api_allowlist", "paid_api_allowlist: [deepseek]\n"),
    ("codex", "fallback_chain", 'fallback_chain: ["claude-code:haiku"]\n'),
    ("claude-code", "capabilities", "capabilities:\n  json_schema: null\n"),
    ("claude-code", "help_pages", 'help_pages:\n  claude: ["--evil"]\n'),
    ("codex", "limits", 'limits:\n  usage: ["never"]\n'),
])
def test_a_project_layer_key_outside_models_and_efforts_is_ignored_with_one_warning(tmp_path, caplog, harness, key,
                                                                                   text):
    project = tmp_path / "project"
    default = profiles.load_profile(harness)
    path = write_layer(project / ".hermes" / "harness", harness, text + "models:\n  pick: project-model\n")
    caplog.set_level(logging.WARNING)

    profile = profiles.load_profile(harness, project)

    assert getattr(profile, key) == getattr(default, key)
    assert profiles.resolve_model(profile, "pick") == "project-model"
    warned = [r.getMessage() for r in caplog.records if str(path) in r.getMessage()]
    assert len(warned) == 1 and key in warned[0]


def test_project_models_and_efforts_still_apply_without_a_warning(tmp_path, caplog):
    project = tmp_path / "project"
    write_layer(project / ".hermes" / "harness", "codex", "models:\n  fast: gpt-x\nefforts:\n  high: e-high\n")
    caplog.set_level(logging.WARNING)

    profile = profiles.load_profile("codex", project)

    assert profiles.resolve_model(profile, "fast") == "gpt-x" and profile.efforts["high"] == "e-high"
    assert caplog.records == []


@pytest.mark.parametrize("binary", ["/tmp/x", "../x", "bin/claude", "..", "claude --evil"])
def test_a_user_layer_whose_binary_is_not_a_bare_command_name_is_rejected(caplog, binary):
    path = write_layer(user_dir(), "claude-code", "binary: %r\nmodels:\n  opus: user-id\n" % binary)
    caplog.set_level(logging.WARNING)

    profile = profiles.load_profile("claude-code")

    assert profile.binary == "claude" and profiles.resolve_model(profile, "opus") == "claude-opus-5-5"
    assert any(str(path) in r.getMessage() and "binary" in r.getMessage() for r in caplog.records)


def test_a_user_layer_may_name_another_bare_command_and_set_the_security_keys():
    write_layer(user_dir(), "pi", 'binary: pi-beta\npaid_api_allowlist: [deepseek]\nfallback_chain: ["codex:x"]\n')

    profile = profiles.load_profile("pi")

    assert (profile.binary, profile.paid_api_allowlist, profile.fallback_chain) == ("pi-beta", ("deepseek",),
                                                                                   ("codex:x",))


def test_a_project_at_home_does_not_read_the_user_layer_again_as_a_project_layer(isolated_home, caplog):
    write_layer(user_dir(), "codex", 'fallback_chain: ["claude-code:haiku"]\n')
    caplog.set_level(logging.WARNING)

    profile = profiles.load_profile("codex", isolated_home)

    assert profile.fallback_chain == ("claude-code:haiku",) and caplog.records == []


def test_help_login_and_launch_run_one_absolute_executable_and_skip_relative_path_entries(fake_bin, tmp_path,
                                                                                          monkeypatch):
    from hr_steps import make_spec

    from harnessrunner.api import Runner

    fake_bin.install("claude")
    marker = tmp_path / "evil-ran"
    evil = tmp_path / "project" / "relbin" / "claude"
    evil.parent.mkdir(parents=True)
    evil.write_text("#!/bin/sh\ntouch '%s'\nexit 1\n" % marker)
    evil.chmod(0o755)
    monkeypatch.chdir(tmp_path)  # from Hermes' own cwd the relative entry names nothing
    monkeypatch.setenv("PATH", "relbin::%s:/usr/bin:/bin" % fake_bin.dir)
    profiles._CHECKED.clear()

    result = Runner().run_step(make_spec(tmp_path))

    assert not marker.exists() and result.exit_status == 0, result.reply
    exes = {record["exe"] for record in fake_bin.log("claude") if "exe" in record}
    kinds = {("help" if "--help" in r["argv"] else "login" if r["argv"][:1] == ["auth"] else "run")
             for r in fake_bin.log("claude") if "argv" in r}
    assert exes == {str(fake_bin.dir / "claude")} and kinds == {"help", "login", "run"}


def test_host_git_and_the_child_path_never_take_a_relative_path_entry(fake_bin, tmp_path, monkeypatch):
    from hr_steps import git_tree, make_spec

    from harnessrunner.api import Runner

    tree = git_tree(tmp_path)
    fake_bin.install("claude", runs=[{"actions": [["/usr/bin/env", "hrinterp"]]}])  # a launcher resolved via env
    marker = tmp_path / "evil-ran"
    for name in ("git", "hrinterp"):
        evil = tree / "relbin" / name
        evil.parent.mkdir(exist_ok=True)
        evil.write_text("#!/bin/sh\necho %s >> '%s'\nexit 1\n" % (name, marker))
        evil.chmod(0o755)
    monkeypatch.chdir(tree)  # the step cwd: here `relbin` names the planted files
    monkeypatch.setenv("PATH", "relbin::%s:/usr/bin:/bin" % fake_bin.dir)
    profiles._CHECKED.clear()

    result = Runner().run_step(make_spec(tmp_path))

    assert not marker.exists(), marker.read_text()
    [run] = fake_bin.runs("claude")
    assert all(os.path.isabs(entry) for entry in run["env"]["PATH"].split(os.pathsep)), run["env"]["PATH"]
    assert result.exit_status == 0, result.reply
