"""Layered harness profiles (REQ-004, REQ-005, REQ-025, REQ-026).

Layers, later wins: the plugin default `profiles/<harness>.yaml`, the user profile
`$HERMES_HOME/harness/<harness>.yaml`, the project pipeline `<project>/.hermes/harness/<harness>.yaml`.
Dicts merge deeply, lists are replaced, `null` removes a key. A project layer arrives with a cloned
repo, so it may set only `models` and `efforts`; a layer whose `binary` is not a bare command name
(looked up on PATH) is rejected. The command runs as one absolute executable found in the absolute PATH
entries (`executable`), the same file for `--help`, the login check and the launch. A profile carries the binary, the
CLI capabilities with the flags they need (checked against `--help`), model aliases, the effort
table, limit patterns, the fallback chain and — Pi only — the paid-API allowlist.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from hermes_constants import get_hermes_home

from . import _yaml as yaml
from .api import EFFORTS, HARNESSES

logger = logging.getLogger(__name__)
DEFAULTS = Path(__file__).resolve().parent / "profiles"
LIMIT_KINDS = ("usage", "rate", "reset")
PROJECT_KEYS = ("models", "efforts")  # all a cloned repo may set: no binary, flags, chain or paid API
COMMAND_NAME = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class Profile:
    harness: str
    binary: str
    help_pages: dict[str, list[str]]
    capabilities: dict[str, dict]
    models: dict[str, str]
    efforts: dict[str, str]
    limits: dict[str, tuple[str, ...]]
    fallback_chain: tuple[str, ...]
    paid_api_allowlist: tuple[str, ...]
    default_capabilities: dict[str, str | None] = field(default_factory=dict)  # name -> documented fallback
    oauth_allowlist: tuple[str, ...] = ()  # trusted user/default Pi only


@dataclass(frozen=True)
class EffortChoice:
    value: str | None  # what the harness gets
    level: str | None  # the level actually used, recorded in StepResult.effort
    warning: str | None


@dataclass(frozen=True)
class Availability:
    enabled: bool
    fallbacks: dict[str, str]  # capability -> documented fallback in use
    warnings: tuple[str, ...]
    binary: str | None = None  # the absolute executable that was checked; launch and login use it too


_CHECKED: dict[tuple, Availability] = {}  # CLI build and profile -> its check (cli_availability)
_CHECKING: dict[tuple, threading.Lock] = {}  # one lock per key: a hung CLI holds up only its own steps
_CHECK_LOCK = threading.Lock()


def merge(base: dict, layer: dict) -> dict:
    out = dict(base)
    for key, value in layer.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        elif isinstance(value, dict):
            out[key] = merge({}, value)
        else:
            out[key] = value
    return out


def _read_layer(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ValueError("%s is not valid YAML: %s" % (path, exc)) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("%s must hold a mapping, not %s" % (path, type(data).__name__))
    return data


def load_profile(harness: str, project: Path | None = None) -> Profile:
    if harness not in HARNESSES:
        raise ValueError("unknown harness %r (one of %s)" % (harness, HARNESSES))
    name = harness + ".yaml"
    default = merge({}, _read_layer(DEFAULTS / name))
    user = get_hermes_home() / "harness" / name
    data = merge(default, _trusted(user, _read_layer(user)))
    if project:
        path = Path(project) / ".hermes" / "harness" / name
        if path.resolve() != user.resolve():  # a project at HOME holds the user layer itself
            data = merge(data, _trusted(path, _project_keys(path, _read_layer(path))))
    return _validated(harness, data, default)


def _project_keys(path: Path, layer: dict) -> dict:
    ignored = sorted(set(layer) - set(PROJECT_KEYS))
    if ignored:
        logger.warning("harness profile %s: ignored %s; a project layer may set only %s", path,
                       ", ".join(ignored), " and ".join(PROJECT_KEYS))
    return {key: value for key, value in layer.items() if key in PROJECT_KEYS}


def _trusted(path: Path, layer: dict) -> dict:
    """The layer, or nothing when its `binary` is not a bare command name."""
    binary = layer.get("binary")
    if binary is None or _command_name(binary):
        return layer
    logger.warning("harness profile %s rejected: binary %r must be a bare command name found on PATH", path, binary)
    return {}


def _command_name(value) -> bool:
    return isinstance(value, str) and COMMAND_NAME.fullmatch(value) is not None and value.strip(".") != ""


def _strings(where: str, value, kind=list) -> None:
    items = value.values() if kind is dict else value
    if not isinstance(value, kind) or not all(isinstance(v, str) for v in items):
        raise ValueError("%s must be a %s of strings: %r" % (where, kind.__name__, value))


def _validated(harness: str, data: dict, default: dict) -> Profile:
    where = "harness profile %s:" % harness
    if not _command_name(data.get("binary")):
        raise ValueError("%s binary must be a command name: %r" % (where, data.get("binary")))
    for key in ("help_pages", "capabilities", "models", "efforts", "limits"):
        if not isinstance(data.get(key, {}), dict):
            raise ValueError("%s %s must be a mapping: %r" % (where, key, data[key]))
    pages = data.get("help_pages", {})
    for page, argv in pages.items():
        _strings("%s help_pages.%s" % (where, page), argv)
    capabilities = data.get("capabilities", {})
    for cap, spec in capabilities.items():
        if not isinstance(spec, dict) or spec.get("page") not in pages:
            raise ValueError("%s capability %s needs a known help page: %r" % (where, cap, spec))
        _strings("%s capabilities.%s.flags" % (where, cap), spec.get("flags"))
    models, efforts = data.get("models", {}), data.get("efforts", {})
    _strings(where + " models", models, dict)
    _strings(where + " efforts", efforts, dict)
    if set(efforts) - set(EFFORTS):
        raise ValueError("%s unknown effort levels %s" % (where, sorted(set(efforts) - set(EFFORTS))))
    limits = data.get("limits", {})
    for kind in LIMIT_KINDS:
        _strings("%s limits.%s" % (where, kind), limits.get(kind, []))
        for pattern in limits.get(kind, []):
            re.compile(pattern)
    chain = data.get("fallback_chain", [])
    _strings(where + " fallback_chain", chain)
    for entry in chain:
        if entry.partition(":")[0] not in HARNESSES or not entry.partition(":")[2]:
            raise ValueError("%s fallback_chain entry %r is not <harness>:<model>" % (where, entry))
    paid = data.get("paid_api_allowlist", [])
    _strings(where + " paid_api_allowlist", paid)
    oauth = data.get("oauth_allowlist", [])
    _strings(where + " oauth_allowlist", oauth)
    if paid and harness != "pi":
        raise ValueError("%s paid_api_allowlist is allowed only for pi" % where)
    if oauth and harness != "pi":
        raise ValueError("%s oauth_allowlist is allowed only for pi" % where)
    overlap = set(paid) & set(oauth)
    if overlap:
        raise ValueError("%s paid_api_allowlist and oauth_allowlist must be disjoint (overlap: %s)"
                         % (where, ", ".join(sorted(overlap))))
    documented = {cap: spec.get("fallback") for cap, spec in default.get("capabilities", {}).items()
                  if isinstance(spec, dict)}
    return Profile(harness, data["binary"], dict(pages), dict(capabilities), dict(models), dict(efforts),
                   {kind: tuple(limits.get(kind, [])) for kind in LIMIT_KINDS}, tuple(chain), tuple(paid),
                   documented, oauth_allowlist=tuple(oauth))


def resolve_model(profile: Profile, name: str | None) -> str | None:
    """An alias from the profile table; any other name is taken as a full model id."""
    return profile.models.get(name, name) if name else None


def is_oauth_only(profile: Profile, model: str | None) -> bool:
    """Whether this Pi profile's resolved provider is configured for OAuth only."""
    provider, separator, _ = (model or "").partition("/")
    return profile.harness == "pi" and bool(separator) and provider in profile.oauth_allowlist


def resolve_effort(profile: Profile, level: str | None) -> EffortChoice:
    """The level itself when the table has it, else the nearest higher one, else the highest lower one."""
    if level is None:
        return EffortChoice(None, None, None)
    if level not in EFFORTS:
        raise ValueError("unknown effort level %r (one of %s)" % (level, EFFORTS))
    if level in profile.efforts:
        return EffortChoice(profile.efforts[level], level, None)
    index = EFFORTS.index(level)
    candidates = [lvl for lvl in (*EFFORTS[index + 1:], *reversed(EFFORTS[:index])) if lvl in profile.efforts]
    used = candidates[0] if candidates else None
    warning = "%s lacks effort %s; using %s" % (profile.harness, level, used or "the harness default")
    logger.warning(warning)
    return EffortChoice(profile.efforts.get(used), used, warning)


def executable(command: str, env: dict | None = None) -> str | None:
    """The absolute path `command` runs as: the first executable regular file of that name in an absolute PATH
    entry. Relative and empty entries are skipped, since from another cwd they name another file."""
    for entry in ((os.environ if env is None else env).get("PATH") or "").split(os.pathsep):
        candidate = os.path.join(entry, command)
        if os.path.isabs(entry) and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def read_help(profile: Profile, env: dict | None = None, binary: str | None = None) -> dict[str, str]:
    """The `--help` text of every help page; an absent or failing binary gives an empty page."""
    binary = binary or executable(profile.binary, env)
    pages = {}
    for page, argv in profile.help_pages.items():
        if binary is None:
            pages[page] = ""
            continue
        try:
            proc = subprocess.run([binary, *argv], capture_output=True, text=True, timeout=30, env=env)
            pages[page] = proc.stdout + proc.stderr if proc.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            pages[page] = ""
    return pages


def _has_flag(text: str, flag: str) -> bool:
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(flag), text) is not None


def check_capabilities(profile: Profile, help_pages: dict[str, str]) -> Availability:
    """Each capability whose flags are missing from its help page, or that the profile dropped, uses
    its documented fallback; one without a fallback disables the harness. Every gap is warned."""
    enabled, fallbacks, warnings = True, {}, []
    for cap in sorted(set(profile.capabilities) | set(profile.default_capabilities)):
        spec = profile.capabilities.get(cap)
        if spec is None:
            gap = "capability %s is not in the profile" % cap
        else:
            text = help_pages.get(spec["page"], "")
            missing = [flag for flag in spec["flags"] if not _has_flag(text, flag)]
            if not missing:
                continue
            gap = ("`%s %s` gave no help" % (profile.binary, " ".join(profile.help_pages[spec["page"]]))
                   if not text else "%s lacks %s" % (profile.binary, ", ".join(missing)))
        fallback = (spec or {}).get("fallback") or profile.default_capabilities.get(cap)
        if fallback:
            fallbacks[cap] = fallback
            warnings.append("%s: %s; %s falls back to %s" % (profile.harness, gap, cap, fallback))
        else:
            enabled = False
            warnings.append("%s disabled: %s (needed for %s)" % (profile.harness, gap, cap))
    for warning in warnings:
        logger.warning(warning)
    return Availability(enabled, fallbacks, tuple(warnings))


def cli_availability(profile: Profile, env: dict) -> Availability:
    """`check_capabilities` against the installed CLI, run once per CLI build (path and mtime) and profile:
    the check made when the plugin registers holds for every later step, and a CLI updated while Hermes
    runs is checked again before its next step (REQ-026)."""
    binary = executable(profile.binary, env)
    try:
        build = (os.path.realpath(binary), os.stat(binary).st_mtime_ns) if binary else None
    except OSError:
        build = None
    if build is None:  # not cached: an install shows up at the next step
        warning = "%s disabled: `%s` is not installed" % (profile.harness, profile.binary)
        logger.warning(warning)
        return Availability(False, {}, (warning,))
    key = (build, json.dumps([profile.binary, profile.help_pages, profile.capabilities,
                              profile.default_capabilities], sort_keys=True))
    with _CHECK_LOCK:
        lock = _CHECKING.setdefault(key, threading.Lock())
    with lock:  # one check per CLI build: a step waits for the check of its CLI that is already running
        if key not in _CHECKED:
            _CHECKED[key] = check_capabilities(profile, read_help(profile, env, binary))
        return replace(_CHECKED[key], binary=binary)
