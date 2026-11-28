"""Memory Bank inside harnesses (REQ-022 … REQ-024).

Every harness of a run gets the same absolute MB_PATH (`auth.child_env`). The step's agent type is
rendered by the skill's `mb-agent-render.py` for the harness and handed to the adapter as a prompt
file that is appended to the harness's own system prompt, never replacing it. The preflight checks
that the harness's skills directory holds Memory Bank from the configured skill source
(`$MB_SKILLS_ROOT`, else `~/.claude/skills/memory-bank`) — the same links the skill's installer makes.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

logger = logging.getLogger(__name__)
HOSTS = {"claude-code": "claude", "codex": "codex", "pi": "pi"}  # harness -> mb-agent-render.py --host
AGENT_TYPE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
FRONTMATTER = re.compile(r"\A---\n.*?\n---\n", re.S)


def skill_source() -> Path:
    configured = os.environ.get("MB_SKILLS_ROOT")
    return Path(configured).expanduser() if configured else Path.home() / ".claude" / "skills" / "memory-bank"


def skills_dir(harness: str) -> Path:
    """Where the harness looks for skills (as install.sh places its aliases)."""
    if harness == "codex":
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "skills"
    return Path.home() / (".claude/skills" if harness == "claude-code" else ".pi/agent/skills")


def install_command(harness: str) -> str:
    return "bash %s --clients %s" % (shlex.quote(str(skill_source() / "install.sh")), harness)


def preflight(harness: str) -> str | None:
    """None when the harness has Memory Bank from the configured source; else why, with the install command."""
    installed, source = skills_dir(harness) / "memory-bank", skill_source()
    if not installed.exists():
        why = "%s has no Memory Bank at %s" % (harness, installed)
    elif installed.resolve() != source.resolve():
        why = "%s has Memory Bank from %s, not from the configured %s" % (harness, installed.resolve(), source)
    else:
        return None
    reason = "%s blocked: %s; fix: %s" % (harness, why, install_command(harness))
    logger.warning(reason)
    return reason


def agent_prompt(harness: str, agent_type: str | None, workdir: Path, env: dict) -> Path | None:
    """Render the agent for the harness into `<workdir>/agent-prompt.md`; ValueError when it cannot be."""
    if agent_type is None:
        return None
    if not AGENT_TYPE.fullmatch(agent_type):
        raise ValueError("agent type %r is not an agent name" % agent_type)
    source = skill_source()
    agent = source / "agents" / (agent_type + ".md")
    if not agent.is_file():
        raise ValueError("agent %s is not in the Memory Bank skill at %s" % (agent_type, source))
    script = source / "scripts" / "mb-agent-render.py"
    argv = [sys.executable, str(script), str(agent), "--skill-dir", str(source), "--host", HOSTS[harness]]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("mb-agent-render.py failed for agent %s: %s" % (agent_type, type(exc).__name__)) from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise ValueError("mb-agent-render.py failed for agent %s (exit %s)" % (agent_type, proc.returncode))
    target = workdir / "agent-prompt.md"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(_body(proc.stdout))
    return target


def _body(rendered: str) -> str:
    """The prompt text: a Codex TOML role gives its developer_instructions; Markdown loses its frontmatter."""
    try:
        role = tomllib.loads(rendered)
    except tomllib.TOMLDecodeError:
        role = {}
    if isinstance(role.get("developer_instructions"), str):
        return role["developer_instructions"]
    return FRONTMATTER.sub("", rendered, count=1).lstrip("\n")
