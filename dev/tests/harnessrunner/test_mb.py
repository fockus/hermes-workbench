"""Memory Bank inside harnesses (Task 11; REQ-022 … REQ-024): one absolute MB_PATH for every harness,
the step's MB agent prompt rendered for the harness and appended to its system prompt, and a preflight
that blocks a harness without Memory Bank from the configured skill source, with the install command."""

from pathlib import Path

import pytest
from hr_fakes import FakeBin
from hr_steps import codex_config, make_spec, opt

from harnessrunner import mb
from harnessrunner.auth import child_env
from harnessrunner.runner import Runner


def renders(skill: Path) -> list[list[str]]:
    return [r["argv"] for r in FakeBin(skill / "scripts").log("mb-agent-render.py")]


def test_mb_path_every_harness_gets_the_same_absolute_bank(tmp_path, fake_bin):
    fake_bin.install("claude")
    fake_bin.install("codex")
    runner = Runner()

    runner.run_step(make_spec(tmp_path, task_id="t-claude"))
    runner.run_step(make_spec(tmp_path, task_id="t-codex", harness="codex"))

    bank = str(tmp_path / ".memory-bank")
    envs = [fake_bin.runs("claude")[0]["env"], fake_bin.runs("codex")[0]["env"], child_env("pi", Path(bank))]
    assert {env["MB_PATH"] for env in envs} == {bank}


def test_mb_agent_prompt_claude_appended_from_the_claude_render(tmp_path, fake_bin):
    fake_bin.install("claude")

    result = Runner().run_step(make_spec(tmp_path, agent_type="mb-reviewer"))

    argv = fake_bin.runs("claude")[0]["argv"]
    prompt = opt(argv, "--append-system-prompt")
    assert result.exit_status == 0
    assert prompt.startswith("RENDERED-AGENT mb-reviewer host=claude") and "name:" not in prompt
    assert "--system-prompt" not in argv and "--system-prompt-file" not in argv
    assert renders(fake_bin.skill) == [[str(fake_bin.skill / "agents" / "mb-reviewer.md"), "--skill-dir",
                                        str(fake_bin.skill), "--host", "claude"]]


def test_mb_agent_prompt_codex_goes_into_developer_instructions(tmp_path, fake_bin):
    fake_bin.install("codex")

    Runner().run_step(make_spec(tmp_path, harness="codex", agent_type="mb-reviewer"))

    config = codex_config(fake_bin.runs("codex")[0]["argv"])
    assert config["developer_instructions"] == '"RENDERED-AGENT mb-reviewer host=codex\\nSecond line."'
    assert not {"base_instructions", "model_instructions_file", "instructions"} & set(config)


def test_mb_agent_prompt_pi_is_rendered_for_pi(tmp_path, fake_bin):
    env = child_env("pi", tmp_path / ".memory-bank")

    path = mb.agent_prompt("pi", "mb-reviewer", tmp_path, env)

    assert path.read_text().startswith("RENDERED-AGENT mb-reviewer host=pi")
    assert renders(fake_bin.skill)[0][-2:] == ["--host", "pi"]


def test_mb_agent_prompt_absent_without_agent_type(tmp_path, fake_bin):
    fake_bin.install("claude")

    Runner().run_step(make_spec(tmp_path))

    assert "--append-system-prompt" not in fake_bin.runs("claude")[0]["argv"]
    assert renders(fake_bin.skill) == []


@pytest.mark.parametrize("agent_type", ["../secrets", "mb-missing"])
def test_mb_agent_prompt_unknown_agent_type_fails_the_step_unstarted(tmp_path, fake_bin, agent_type):
    fake_bin.install("claude")

    result = Runner().run_step(make_spec(tmp_path, agent_type=agent_type))

    assert result.exit_status != 0 and "agent" in result.reply
    assert fake_bin.runs("claude") == []


def test_mb_preflight_harness_without_memory_bank_is_blocked_with_install_command(tmp_path, fake_bin, caplog,
                                                                                isolated_home):
    fake_bin.install("codex")
    (isolated_home / ".codex/skills/memory-bank").unlink()

    result = Runner().run_step(make_spec(tmp_path, harness="codex"))

    assert result.exit_status != 0 and fake_bin.runs("codex") == []
    assert "fix: bash %s/install.sh --clients codex" % fake_bin.skill in result.reply
    assert "codex" in caplog.text and "install.sh" in caplog.text


def test_mb_preflight_foreign_skill_source_is_blocked(tmp_path, fake_bin, isolated_home):
    fake_bin.install("claude")
    other = tmp_path / "other-skill"
    other.mkdir()
    link = isolated_home / ".claude/skills/memory-bank"
    link.unlink()
    link.symlink_to(other)

    result = Runner().run_step(make_spec(tmp_path))

    assert result.exit_status != 0 and fake_bin.runs("claude") == []
    assert str(other) in result.reply and "install.sh --clients claude-code" in result.reply


def test_mb_preflight_blocked_harness_routes_the_role_along_its_fallback_chain(tmp_path, fake_bin, isolated_home):
    fake_bin.install("codex")
    fake_bin.install("claude")
    (isolated_home / ".codex/skills/memory-bank").unlink()
    (isolated_home / ".hermes/harness").mkdir(parents=True, exist_ok=True)
    (isolated_home / ".hermes/harness/codex.yaml").write_text('fallback_chain: ["claude-code:opus"]\n')

    result = Runner().run_step(make_spec(tmp_path, harness="codex"))

    assert result.exit_status == 0 and result.harness == "claude-code"
    assert result.fallback_used == "claude-code:opus" and fake_bin.runs("codex") == []


def test_mb_preflight_passes_for_the_configured_source(fake_bin):
    assert mb.preflight("claude-code") is None and mb.preflight("codex") is None and mb.preflight("pi") is None


def test_mb_skill_source_defaults_to_the_claude_skill(monkeypatch, isolated_home):
    monkeypatch.delenv("MB_SKILLS_ROOT", raising=False)

    assert mb.skill_source() == isolated_home / ".claude/skills/memory-bank"


def test_mb_render_failure_names_the_renderer_and_its_exit(tmp_path, fake_bin):
    FakeBin(fake_bin.skill / "scripts").install("mb-agent-render.py", render_exit=3)

    with pytest.raises(ValueError, match="mb-agent-render.py failed .*exit 3"):
        mb.agent_prompt("claude-code", "mb-reviewer", tmp_path, child_env("claude-code", tmp_path / ".memory-bank"))
