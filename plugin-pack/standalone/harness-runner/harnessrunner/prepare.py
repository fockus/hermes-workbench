"""One attempt of a step made ready to launch (design.md § Interfaces, REQ-004 … REQ-012, REQ-022, REQ-026).

`prepare` resolves the profile (model alias, effort level), builds the step env, checks the CLI build and
the login, renders the MB agent prompt and the output schema, and returns the adapter `Plan`; a harness
that may not start comes back as a refused StepResult instead. The env is the scrubbed child env plus what
the allowlisted variables the process hooks add (`hook_env`), with the user's own HOME; a hook can never set a
runner-owned, credential, loader or git setting, and the guard's push block goes in last. One absolute executable is
resolved for the CLI check, the login check and the launch. Codex has network unless the step sets it to false.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from . import guard, hostgit, mb, schema, uc
from .adapters import MODULES, Plan
from .api import StepResult, StepSpec
from .auth import LoginDecision, check_login, child_env
from .backstop import STEP_ENV
from .limits import REFUSED, Failure
from .observe import mask
from .process import EXIT_FAILED, EXIT_REFUSED, Extras, Hook
from .profiles import EffortChoice, Profile, cli_availability, is_oauth_only, load_profile, resolve_effort, resolve_model
from .store import harness_dir, task_key

logger = logging.getLogger(__name__)
# Pi resolves `--session` also as a path or an id prefix; every id the runner records is Pi's full UUID
PI_SESSION = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
HOOK_PREFIXES = ("HR_", "MCP_")  # the variables a process hook may add
HOOK_DENY = re.compile(r"TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|API_?KEY|_KEY$", re.I)
HOOK_GIT_KEY = re.compile(r"hr\.[A-Za-z0-9][A-Za-z0-9.-]*")


@dataclass(frozen=True)
class Prepared:
    profile: Profile
    base: dict  # the StepResult fields known before the run
    plan: Plan | None = None
    env: dict | None = None
    refused: tuple[StepResult, Failure | None] | None = None  # set instead of plan/env when it may not start


def hook_env(task_id: str, extras: Sequence[Extras]) -> dict[str, str]:
    """What the process hooks may add: variables of their own namespaces (HOOK_PREFIXES, never one that names
    a credential) and git config entries with an `hr.` key. Anything else (auth tokens, interpreter or loader
    startup, git config or exec settings, runner-owned variables) is ignored, with one warning by name."""
    added = {k: v for extra in extras for k, v in extra.env.items()}
    kept = {k: v for k, v in added.items() if k.startswith(HOOK_PREFIXES) and not HOOK_DENY.search(k)}
    entries, consumed = [], {"GIT_CONFIG_COUNT"} if "GIT_CONFIG_COUNT" in added else set()
    try:
        count = max(int(added.get("GIT_CONFIG_COUNT") or 0), 0)
    except ValueError:
        count = 0
    for n in range(count):
        key, value = added.get("GIT_CONFIG_KEY_%d" % n), added.get("GIT_CONFIG_VALUE_%d" % n)
        if key is not None and value is not None and HOOK_GIT_KEY.fullmatch(key):
            entries.append((key, value))
            consumed |= {"GIT_CONFIG_KEY_%d" % n, "GIT_CONFIG_VALUE_%d" % n}
    for n, (key, value) in enumerate(entries):
        kept["GIT_CONFIG_KEY_%d" % n], kept["GIT_CONFIG_VALUE_%d" % n] = key, value
    if entries:
        kept["GIT_CONFIG_COUNT"] = str(len(entries))
    ignored = sorted(set(added) - set(kept) - consumed)
    if ignored or len(entries) < count:
        logger.warning("harness %s: a process hook may not set %s; ignored", mask(task_id),
                       mask(", ".join(ignored + (["git config keys outside hr.*"] if len(entries) < count else []))))
    return kept


def step_env(step: StepSpec, extras: Sequence[Extras], workdir: Path) -> dict[str, str]:
    """The child env, the hooks' allowed variables and the step marker; then the push block (its files in
    `workdir`). GitError when the push block cannot be set."""
    env = child_env(step.harness, step.mb_path)
    env.update(hook_env(step.task_id, extras))
    uc.on_path(env, workdir)  # the step's own uc dir, nothing else a hook names
    env[STEP_ENV] = step.task_id
    return guard.lock_down(env, step.cwd, workdir)  # after the hooks' env, so their GIT_CONFIG_* entries stay and ours win


def prepare(step: StepSpec, hooks: Sequence[Hook], protected: tuple[str, ...], *,
            pinned_model: str | None = None) -> Prepared:
    profile = load_profile(step.harness, step.cwd)
    model = pinned_model if pinned_model is not None else resolve_model(profile, step.model)
    effort = resolve_effort(profile, step.effort)
    extras = [hook(step) for hook in hooks]
    workdir = harness_dir("runs") / task_key(step.task_id)
    workdir.mkdir(mode=0o700, exist_ok=True)
    try:
        env = step_env(step, extras, workdir)
    except hostgit.GitError as exc:  # a remote left unread would keep its push URL: the step does not start
        base = {"step_file": step.step_file, "harness": step.harness, "model": model or "", "effort": effort.level,
                "auth_method": "none", "structured": None, "schema_errors": (), "fallback_used": None}
        reason = ("harness step not started: the push block cannot be set (%s); fix: repair the git config of the "
                  "step's repository and its submodules" % exc)
        return Prepared(profile, base, refused=(refusal(step, base, reason, EXIT_REFUSED), Failure(REFUSED)))
    cli = cli_availability(profile, env)  # REQ-026: a CLI that lost a flag is off, or uses the fallback
    effort = EffortChoice(None, None, None) if "effort" in cli.fallbacks else effort
    # No adapter in this build (Pi before phase 2), a disabled harness, or no Memory Bank from the
    # configured source: handled like a refused login.
    blocked = ("%s not started: this build has no adapter for it" % step.harness if step.harness not in MODULES
               else mb.preflight(step.harness) if cli.enabled
               else "; ".join(cli.warnings) + "; fix: hermes harness doctor") or guard.git_floor(env, step.cwd)
    if pinned_model is not None and step.harness == "pi" and not is_oauth_only(profile, model):
        blocked = "Kanban Pi delegation requires an OAuth-only provider"
    login = LoginDecision(False, "none", blocked) if blocked else check_login(profile, model, env, cli.binary)
    base = {"step_file": step.step_file, "harness": step.harness, "model": model or "", "effort": effort.level,
            "auth_method": login.auth_method, "structured": None, "schema_errors": (), "fallback_used": None}
    if not login.start:
        return Prepared(profile, base, refused=(refusal(step, base, login.reason or "", EXIT_REFUSED),
                                                Failure(REFUSED)))
    if step.harness == "pi" and step.session_id is not None and not PI_SESSION.fullmatch(step.session_id):
        return Prepared(profile, base, refused=(refusal(step, base, "pi session id must be the full session UUID "
                                                        "the runner recorded, not %r" % step.session_id,
                                                        EXIT_REFUSED), Failure(REFUSED)))
    try:
        prompt_file = mb.agent_prompt(step.harness, step.agent_type, workdir, env)
    except ValueError as exc:
        return Prepared(profile, base, refused=(refusal(step, base, str(exc), EXIT_FAILED), None))
    prompt = step.prompt
    if step.role == "reviewer" and step.session_id is None:  # a new reviewer session: the changes in its prompt
        prompt = hostgit.review_prompt(step.cwd, prompt, guard.SECRETS)
    schema_args: tuple[str, ...] = ()
    if step.output_schema is not None:
        mode = "prompt" if "json_schema" in cli.fallbacks else step.harness
        prompt, schema_args = schema.apply(mode, step.output_schema, prompt, workdir)
    plan = Plan(cli.binary or profile.binary, prompt, model, effort.value, step.session_id, workdir, cwd=step.cwd,
                prompt_file=prompt_file, read_only=step.read_only, network=step.network is not False,
                args=(*schema_args, *guard.native_args(step.harness, step.read_only, protected, workdir),
                      *(a for e in extras for a in e.args)))
    return Prepared(profile, base, plan, env)


def refusal(step: StepSpec, base: dict, reply: str, status: int) -> StepResult:
    return StepResult(reply=reply, session_id=step.session_id or "", tokens=None, exit_status=status, **base)


def failed(step: StepSpec, reply: str, status: int) -> StepResult:
    """A step that ended before any attempt ran (refused by policy, stopped in a pause, broken)."""
    base = {"step_file": step.step_file, "harness": step.harness, "model": step.model or "", "effort": step.effort,
            "auth_method": "none", "structured": None, "schema_errors": (), "fallback_used": None}
    return refusal(step, base, reply, status)
