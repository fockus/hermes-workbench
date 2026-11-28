"""Harness tools and doctor (REQ-020, REQ-027).

The harness_* tools act on the steps of this Hermes process: `harness_list` shows every recorded
step with its state (running, paused, done, failed, stopped) and whether a Runner here drives it now,
`harness_read` returns a bounded tail of a step's stream log, `harness_send` hands text to the Runner
running the step (live stdin or queued for a resume, as the harness allows), `harness_stop` ends a
step, `harness_resume` continues a step from its recorded session. Handlers take Hermes' tool
arguments and return JSON; a bad argument or an unknown step comes back as `{"error": ...}`.

`hermes harness doctor` checks each harness's profile, CLI flags, login and Memory Bank install, for Pi also its
version (>= 1.5.0, the build harnessrunner/SPIKE.md was written against) and that Pi loads the guard extension
(AGR-053), and prints one line with a `fix:` command per failure. It only reads: it never writes to HERMES_HOME.
"""

from __future__ import annotations

import argparse
import dataclasses
import functools
import json
import re
import subprocess
import threading
from pathlib import Path

from . import guard, mb, observe
from .api import HARNESSES
from .auth import check_login, child_env
from .store import SessionStore
from .profiles import Profile, check_capabilities, executable, load_profile, read_help
from .runner import Runner, runner_for
from tools.delegation_redaction import redact_child_value

TOOLSET = "harness"
READ_DEFAULT, READ_MAX = 16000, 65536  # characters harness_read returns by default / at most
LIST_LIMIT = 50
LIST_FIELDS = ("task_id", "harness", "state", "session_id", "exit_status", "resumes_at", "updated")
INSTALL = {"claude-code": "npm install -g @anthropic-ai/claude-code", "codex": "npm install -g @openai/codex",
           "pi": "npm install -g @earendil-works/pi-coding-agent"}
PI_MIN = (1, 5, 0)
_shared: list[Runner] = []
_shared_lock = threading.Lock()


def _runner() -> Runner:
    """The Runner the tools use for steps no Runner here is running (stop of a stale step, resume)."""
    with _shared_lock:
        if not _shared:
            _shared.append(Runner())
        return _shared[0]


def _tool(fn):
    @functools.wraps(fn)
    def handler(args: dict | None = None, **_) -> str:
        try:
            return json.dumps(fn(args or {}), default=str)
        except (ValueError, TypeError, OSError) as exc:
            return json.dumps({"error": str(exc)})
    return handler


def _task(args: dict) -> str:
    task = args.get("task_id")
    if not isinstance(task, str) or not task:
        raise ValueError("task_id is required")
    return task


@_tool
def harness_list(args: dict) -> list[dict]:
    return [{**{k: record.get(k) for k in LIST_FIELDS}, "live": runner_for(record.get("task_id", "")) is not None}
            for record in SessionStore().records()[:LIST_LIMIT]]


@_tool
def harness_read(args: dict) -> dict:
    task = _task(args)
    limit = max(1, min(int(args.get("max_chars") or READ_DEFAULT), READ_MAX))
    path = observe.stream_path(task)
    if not path.is_file():
        raise ValueError("no stream recorded for step %s" % task)
    size = path.stat().st_size
    with path.open("rb") as fh:
        fh.seek(max(0, size - limit))
        text = fh.read().decode(errors="replace")[-limit:]
    if size > limit:  # drop the cut first line
        text = text.partition("\n")[2] or text
    return {"task_id": task, "truncated": size > limit, "text": text}


@_tool
def harness_send(args: dict) -> dict:
    task, text, mode = _task(args), args.get("text"), args.get("mode", "steer")
    if not isinstance(text, str) or not text:
        raise ValueError("text is required")
    runner = runner_for(task)
    if runner is None:
        raise ValueError("step %s is not running in this Hermes process" % task)
    runner.send(task, text, mode)
    return {"task_id": task, "mode": mode, "sent": True}


@_tool
def harness_stop(args: dict) -> dict:
    task = _task(args)
    (runner_for(task) or _runner()).stop(task)
    return {"task_id": task, "stopped": True}


@_tool
def harness_resume(args: dict) -> dict:
    """The result redacted by Hermes' own key-aware redactor: every key and string, and a value by its field name
    (`DB_PASSWORD`), also inside the structured answer and the schema errors."""
    result = json.loads(json.dumps(dataclasses.asdict(_runner().resume(_task(args))), default=str))
    return redact_child_value(result)


def _schema(name: str, description: str, **properties) -> dict:
    required = [key for key in ("task_id", "text") if key in properties]
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}


TASK_ID = {"type": "string", "description": "Task id of the harness step."}
TOOLS = (
    ("harness_list", _schema("harness_list", "List harness steps (Claude Code, Codex, Pi) with their state: "
                             "running, paused, done, failed or stopped."), harness_list),
    ("harness_read", _schema("harness_read", "Read the tail of a harness step's stream (progress, replies).",
                             task_id=TASK_ID, max_chars={"type": "integer", "description": "At most this many "
                                                         "characters (default 16000, max 65536)."}), harness_read),
    ("harness_send", _schema("harness_send", "Send text to a running harness step: steer (now if the harness "
                             "takes live input), queue (after the current turn) or interrupt (stop and resume "
                             "with the text).", task_id=TASK_ID, text={"type": "string"},
                             mode={"type": "string", "enum": ["steer", "queue", "interrupt"]}), harness_send),
    ("harness_stop", _schema("harness_stop", "Stop a harness step and its whole process tree.", task_id=TASK_ID),
     harness_stop),
    ("harness_resume", _schema("harness_resume", "Resume a harness step from its recorded session and wait for "
                               "its result.", task_id=TASK_ID), harness_resume),
)


def doctor() -> tuple[list[str], int]:
    """Output lines and the number of failures over every harness."""
    lines, failures = [], 0
    for harness in HARNESSES:
        found, notes = _check(harness)
        lines.append("%s: ok" % harness if not found else "%s: %d failure(s)" % (harness, len(found)))
        lines += ["%s: %s" % (harness, line) for line in found] + ["%s: warn: %s" % (harness, n) for n in notes]
        failures += len(found)
    return lines, failures


def _check(harness: str) -> tuple[list[str], list[str]]:
    try:
        profile = load_profile(harness, Path.cwd())
    except ValueError as exc:
        return ["profile: %s; fix: correct that profile layer" % exc], []
    found = []
    blocked = mb.preflight(harness)
    if blocked:
        found.append("memory bank: " + blocked)
    env = child_env(harness, Path.cwd() / ".memory-bank")
    binary = executable(profile.binary, env)
    if binary is None:
        return found + ["cli: `%s` is not installed; fix: install it: %s" % (profile.binary, INSTALL[harness])], []
    available = check_capabilities(profile, read_help(profile, env, binary))
    lost = [w for w in available.warnings if w.startswith(harness + " disabled")]
    if lost:
        found.append("cli: %s; fix: upgrade %s: %s" % ("; ".join(lost), harness, _upgrade(harness, binary)))
    if harness == "pi":
        found += _pi_build(env, binary)
    found += ["login: " + reason for reason in _logins(profile, env, binary)]
    return found, [w for w in available.warnings if w not in lost]


def _pi_build(env: dict, binary: str) -> list[str]:
    """AGR-053: pi >= 1.5.0 (a release: `1.5.0-rc.1` is older), and `pi --help` with the guard extension lists the
    flag the extension registers."""
    def run(*argv: str) -> tuple[str, str, int]:
        try:
            proc = subprocess.run([binary, *argv], capture_output=True, text=True, timeout=60, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return "", str(exc), -1
        return proc.stdout, proc.stderr, proc.returncode

    out, err, code = run("--version")
    found = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", out.strip()) if code == 0 else None
    if not found or tuple(map(int, found.groups())) < PI_MIN:
        return ["cli: pi %s is older than %s; fix: upgrade pi: %s" % (
            found[0] if found else "of unknown version (%s)" % (out + err).strip()[:200], ".".join(map(str, PI_MIN)),
            _upgrade("pi", binary))]
    out, err, _ = run("--no-extensions", "--extension", str(guard.PI_GUARD), "--help")
    if "--" + guard.PI_GUARD_FLAG not in out:
        errors = [line for line in err.splitlines() if "Failed to load extension" in line] or [err]
        return ["guard: pi did not load the guard extension %s (%s); fix: run `pi --no-extensions --extension %s "
                "--help` and correct the error it prints" % (guard.PI_GUARD, " ".join(" ".join(errors).split())[-300:]
                                                            or "no error", guard.PI_GUARD)]
    return []


def _upgrade(harness: str, binary: str) -> str:
    if harness == "claude-code":
        return "claude update"
    if "Caskroom" in str(Path(binary).resolve()):
        return "brew upgrade --cask %s" % harness
    return INSTALL[harness] + "@latest"


def _logins(profile: Profile, env: dict, binary: str) -> list[str]:
    """Refusal reasons of the login checks (each with its fix); Pi is checked per allowlisted provider."""
    if profile.harness != "pi":
        models = [None]
    elif not profile.paid_api_allowlist:
        return ["pi has no provider on paid_api_allowlist; fix: add one to paid_api_allowlist in "
                "$HERMES_HOME/harness/pi.yaml"]
    else:
        models = ["%s/doctor" % provider for provider in profile.paid_api_allowlist]
    return [d.reason or "" for d in (check_login(profile, model, env, binary) for model in models) if not d.start]


def setup_cli(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="harness_command")
    sub.add_parser("doctor", help="check every harness profile, login and Memory Bank install; print fix commands")


def cli(args: argparse.Namespace) -> int:
    if getattr(args, "harness_command", None) != "doctor":
        print("usage: hermes harness doctor")
        return 2
    lines, failures = doctor()
    print("\n".join(lines))
    return 1 if failures else 0
