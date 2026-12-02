"""harness-runner unit tests: every test runs with HOME and HERMES_HOME inside its tmp_path, so the
real ~/.hermes, the CLI logins and the skill installs are never written."""

import pytest
from hr_fakes import FakeBin
from hr_steps import join_background

TEARDOWN_JOIN = 60.0  # seconds a test's background steps get to end before its home is torn down


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    yield home
    join_background(TEARDOWN_JOIN)  # before monkeypatch restores HOME/HERMES_HOME (G10)


SKILL_DIRS = {"claude-code": ".claude/skills", "codex": ".codex/skills", "pi": ".pi/agent/skills"}


@pytest.fixture
def fake_bin(tmp_path, monkeypatch, isolated_home):
    """Fake harness CLIs first on PATH, with API keys in the parent env that must never reach them, and a
    fake Memory Bank skill source (`$MB_SKILLS_ROOT`) installed for every harness, so the preflight passes."""
    bin_dir = FakeBin(tmp_path / "bin")
    monkeypatch.setenv("PATH", "%s:/usr/bin:/bin" % bin_dir.dir)
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY"):
        monkeypatch.setenv(key, "sk-test-" + key.lower())
    monkeypatch.delenv("CODEX_HOME", raising=False)
    skill = tmp_path / "mb-skill"
    (skill / "agents").mkdir(parents=True)
    (skill / "agents" / "mb-reviewer.md").write_text("---\nname: mb-reviewer\n---\nReview.\n")
    FakeBin(skill / "scripts").install("mb-agent-render.py")
    monkeypatch.setenv("MB_SKILLS_ROOT", str(skill))
    for skills_dir in SKILL_DIRS.values():
        (isolated_home / skills_dir).mkdir(parents=True)
        (isolated_home / skills_dir / "memory-bank").symlink_to(skill)
    bin_dir.skill = skill
    return bin_dir
