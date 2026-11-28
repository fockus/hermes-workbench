"""Child environment and login checks (REQ-007 … REQ-010).

A harness child gets only allowlisted variables — never ANTHROPIC_API_KEY, OPENAI_API_KEY or
CODEX_API_KEY — plus one absolute MB_PATH. Before a start its login is checked with the CLI's own
status command, run with that same environment; it must exit 0 with a well-formed status (a JSON object,
or Codex's exact status line). Claude Code must be on a claude.ai subscription,
Codex on ChatGPT, and Pi may use a paid API only for providers on its paid_api_allowlist (recorded
as `api`). A refused harness is not started; its role goes along the profile's fallback chain.
Credential stores are never read, and CLI output is never echoed into a reason or a log.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .profiles import Profile, executable

logger = logging.getLogger(__name__)
SCRUBBED = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")
ALLOWED = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ", "LANG", "SSH_AUTH_SOCK")  # the agent: fetch
HARNESS_CONFIG = {"claude-code": ("CLAUDE_CONFIG_DIR",), "codex": ("CODEX_HOME",), "pi": ("PI_CODING_AGENT_DIR",)}
LOGIN_FIX = {"claude-code": "claude auth login", "codex": "codex login"}
CODEX_CHATGPT = "Logged in using ChatGPT"  # the whole status line of `codex login status` on a subscription
CODEX_STATUS = ("Logged in", "Not logged in")  # how every status line of `codex login status` starts


@dataclass(frozen=True)
class LoginDecision:
    start: bool
    auth_method: str  # claude.ai | chatgpt | api, or what was found when refused
    reason: str | None = None  # why the harness is not started, with the fix command
    fallback: tuple[str, ...] = ()  # where the role goes when it is not started


def child_env(harness: str, mb_path: Path, base: dict | None = None) -> dict[str, str]:
    """The allowlisted environment of a harness child, with MB_PATH set to the absolute bank path."""
    if not Path(mb_path).is_absolute():
        raise ValueError("MB_PATH must be absolute: %s" % mb_path)
    base = os.environ if base is None else base
    keep = set(ALLOWED) | set(HARNESS_CONFIG.get(harness, ()))
    env = {k: v for k, v in base.items() if (k in keep or k.startswith("LC_")) and k not in SCRUBBED}
    if "PATH" in env:  # a relative or empty entry names another file from every cwd, also via `#!/usr/bin/env`
        env["PATH"] = os.pathsep.join(e for e in env["PATH"].split(os.pathsep) if os.path.isabs(e))
    env["MB_PATH"] = str(mb_path)
    return env


def _probe(binary: str | None, argv: list[str], env: dict) -> tuple[int, str, str] | None:
    """(exit code, stdout, stderr) of a status command, or None when the binary cannot run."""
    if binary is None:
        return None
    try:
        proc = subprocess.run([binary, *argv], capture_output=True, text=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.returncode, proc.stdout, proc.stderr


def _json_object(text: str) -> dict:
    """A status JSON object; anything else (bad JSON, a list, a string) is no status at all."""
    try:
        status = json.loads(text)
    except ValueError:
        return {}
    return status if isinstance(status, dict) else {}


def _refuse(profile: Profile, found: str, why: str) -> LoginDecision:
    reason = "%s not started: %s" % (profile.harness, why)
    logger.warning(reason)
    return LoginDecision(False, found, reason, profile.fallback_chain)


def check_login(profile: Profile, model: str | None, env: dict, binary: str | None = None) -> LoginDecision:
    """Decide whether the harness of `profile` may start for the resolved `model` id; `binary` is the absolute
    executable the step launches (found on the env's PATH when not given)."""
    binary = binary or executable(profile.binary, env)
    if profile.harness == "pi":
        return _check_pi(profile, model, env, binary)
    argv = ["auth", "status"] if profile.harness == "claude-code" else ["login", "status"]
    probe = _probe(binary, argv, env)
    if probe is None:
        return _refuse(profile, "none", "`%s` is not installed or does not answer" % profile.binary)
    fix = "fix: %s" % LOGIN_FIX[profile.harness]
    if probe[0] != 0:
        return _refuse(profile, "none", "`%s %s` exited with status %s; %s" % (profile.binary, " ".join(argv),
                                                                              probe[0], fix))
    if profile.harness == "claude-code":
        status = _json_object(probe[1])  # the JSON is on stdout; stderr may carry update notices
        method = str(status.get("authMethod") or "none") if status.get("loggedIn") is True else "none"
        if method == "claude.ai":
            return LoginDecision(True, method)
        return _refuse(profile, method, "logged in through %s, not a claude.ai subscription; %s" % (method, fix))
    lines = [line.strip() for line in (probe[1] + "\n" + probe[2]).splitlines()]  # codex prints it on stderr
    statuses = {line for line in lines if line.startswith(CODEX_STATUS)}  # unrelated notices are ignored
    if statuses == {CODEX_CHATGPT}:  # exactly one recognised status, and it is the subscription
        return LoginDecision(True, "chatgpt")
    found = "other" if any(line.startswith("Logged in using ") for line in statuses) else "none"
    return _refuse(profile, found, "not logged in through a ChatGPT subscription; %s" % fix)


def _check_pi(profile: Profile, model: str | None, env: dict, binary: str | None) -> LoginDecision:
    provider = model.partition("/")[0] if model and "/" in model else None
    if provider is None:
        return _refuse(profile, "none", "a Pi step needs a provider/id model, got %r" % model)
    paid = provider in profile.paid_api_allowlist
    oauth = provider in profile.oauth_allowlist
    if not paid and not oauth:
        return _refuse(profile, "none", "provider %s is not on the Pi paid_api_allowlist" % provider)
    flags = ["auth", "check", "--provider", provider, "--json"]
    if oauth:
        flags.append("--no-refresh")
    probe = _probe(binary, flags, env)
    if probe is None:
        return _refuse(profile, "none", "`%s` is not installed or does not answer" % profile.binary)
    status = _json_object(probe[1]) if probe[0] == 0 else {"reason": "exit_status_%d" % abs(probe[0])}
    ready = probe[0] == 0 and status.get("status") == "ready"
    if oauth:
        if ready and status.get("provider") == provider and status.get("authType") == "oauth":
            return LoginDecision(True, "oauth")
        fix = ("sign in to pi with OAuth for %s, then `pi auth check --provider %s --no-refresh`"
               % (provider, provider))
        if ready:
            return _refuse(profile, "none", "provider %s requires OAuth; fix: %s" % (provider, fix))
        return _refuse(profile, "none", "provider %s is not ready for OAuth; fix: %s" % (provider, fix))
    if ready:
        return LoginDecision(True, "api")
    reason = str(status.get("reason") or "")
    why = reason if re.fullmatch(r"[a-z_]{1,64}", reason) else "no readable status"
    return _refuse(profile, "none", "provider %s is not ready (%s); fix: configure %s in pi, then "
                   "`pi auth check --provider %s`" % (provider, why, provider, provider))
