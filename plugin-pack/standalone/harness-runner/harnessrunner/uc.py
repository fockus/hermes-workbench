"""The built-in uc process hook (REQ-021): every harness a `Runner` starts gets `uc` and an MCP bridge.

`hook` (last in every Runner's hooks, so its HR_UC_* values win) makes a private bin dir in the step's run dir
holding only a copy of `scripts/uc`, sets the HR_UC_* variables the command reads (`ucbridge.py`: the step's task,
kanban.db, HERMES_HOME, interpreter and sys.path) and writes `uc-mcp.json` for the MCP side: Claude Code gets
`--mcp-config <file>`, Codex the same server as `-c mcp_servers.uc.*` overrides, Pi the `pi-uc.ts` extension, which
registers it. `on_path` (prepare) puts that bin dir first on the harness PATH, and only that dir; `verdict`
(runner) fails a step whose harness ran `uc fail`, with its reason, once: it takes the marker. `clear` (a new run)
drops one an earlier run left; a resume keeps it, so a `uc fail` written before the runner went down still fails the
attempt it belongs to.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import shutil
import sys
from pathlib import Path

from hermes_cli import kanban_db
from hermes_constants import get_hermes_home

from . import ucbridge
from .api import StepSpec
from .process import EXIT_FAILED, Extras
from .store import harness_dir, task_key

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "uc"
PI_EXTENSION = HERE / "pi-uc.ts"
BIN, CONFIG = "uc-bin", "uc-mcp.json"
logger = logging.getLogger(__name__)
_RELAYS: dict[str, tuple[str, dict[str, str]]] = {}  # task -> the nonce and bridge context of its latest hook


def hook(step: StepSpec) -> Extras:
    workdir = harness_dir("runs") / task_key(step.task_id)
    workdir.mkdir(mode=0o700, exist_ok=True)
    bindir = workdir / BIN
    shutil.rmtree(bindir, ignore_errors=True)
    bindir.mkdir(mode=0o700)
    shutil.copyfile(SCRIPT, bindir / "uc")
    os.chmod(bindir / "uc", 0o700)
    env = {"HR_UC_TASK": step.task_id, "HR_UC_HARNESS": step.harness, "HR_UC_DIR": str(workdir),
           "HR_UC_KANBAN_DB": str(kanban_db.kanban_db_path()), "HR_UC_HERMES_HOME": str(get_hermes_home()),
           "HR_UC_SYSPATH": os.pathsep.join(p for p in sys.path if os.path.isabs(p)),
           "HR_UC_PYTHON": sys.executable, "HR_UC_BRIDGE": str(HERE / "ucbridge.py"), "HR_UC_BIN": str(bindir),
           **({"HR_UC_RELAY": secrets.token_hex(16)} if step.harness == "codex" else {})}  # only Codex relays
    _RELAYS[step.task_id] = (env.get("HR_UC_RELAY", ""), {key: env[key] for key in ucbridge.ENV})
    server = {"command": str(bindir / "uc"), "args": ["mcp"], "env": dict(env)}
    config = workdir / CONFIG
    fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"mcpServers": {"uc": server}}, fh)
    return Extras({**env, "HR_UC_MCP": str(config)}, _args(step.harness, config, server))


def _args(harness: str, config: Path, server: dict) -> tuple[str, ...]:
    if harness == "claude-code":
        return ("--mcp-config", str(config))
    if harness == "codex":  # TOML values: a JSON string is a TOML basic string
        table = ", ".join("%s = %s" % (key, json.dumps(value)) for key, value in server["env"].items())
        return ("-c", "mcp_servers.uc.command=%s" % json.dumps(server["command"]),
                "-c", "mcp_servers.uc.args=%s" % json.dumps(server["args"]), "-c", "mcp_servers.uc.env={%s}" % table)
    return ("--extension", str(PI_EXTENSION))


def relay(task_id: str, lines) -> None:
    """Deliver the operations a sandboxed `uc` printed (`ucbridge.RELAY` lines, from the harness's stream) for the
    step's latest hook; a line without that hook's nonce (an old log, a forged echo) is ignored."""
    nonce, ctx = _RELAYS.get(task_id, ("", {}))
    for line in lines:
        mark, sent, payload = (str(line).split(" ", 2) + ["", ""])[:3]
        if mark != ucbridge.RELAY or not nonce or not hmac.compare_digest(sent, nonce):
            continue
        try:
            request = json.loads(payload)
            ucbridge.deliver(ctx, str(request["op"]), str(request["text"]))
        except (ValueError, KeyError, TypeError, OSError, ucbridge.UcError) as exc:
            logger.warning("uc relay for %s not delivered: %s", task_id, exc)


def on_path(env: dict[str, str], workdir: Path) -> dict[str, str]:
    """The step's own uc bin dir first on PATH; a HR_UC_BIN naming any other dir is not put there."""
    bindir = str(workdir / BIN)
    if env.get("HR_UC_BIN") == bindir:
        env["PATH"] = os.pathsep.join(p for p in (bindir, env.get("PATH")) if p)
    return env


def clear(task_id: str) -> None:
    """A new run of the step: a `uc fail` an earlier run left is not its own."""
    (harness_dir("runs") / task_key(task_id) / ucbridge.FAIL).unlink(missing_ok=True)


def verdict(workdir: Path, reply: str, status: int) -> tuple[str, int, bool]:
    """The step's reply and status, failed with the reason when its harness ran `uc fail` (True: the marker is
    taken, so it fails no later resume)."""
    marker = workdir / ucbridge.FAIL
    try:
        reason = marker.read_text().strip()
    except OSError:
        return reply, status, False
    marker.unlink(missing_ok=True)
    return "uc fail: %s" % (reason or "no reason given"), status or EXIT_FAILED, True
