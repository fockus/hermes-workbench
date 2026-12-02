"""Drives the harness-runner product through its public seams only.

Seams (design.md § Interfaces plus the orchestrator's wave-1 decisions): `harnessrunner.api`
exports StepSpec, StepResult, HarnessRunner and `Runner(clock=time.time, sleep=time.sleep)`;
a failed step is a StepResult with a non-zero `exit_status`; `harnessrunner.register(ctx)`
registers the harness_* tools and the `hermes harness` CLI command.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import json
import time
from pathlib import Path

from hr_contract_support import Sandbox, report, require, violation

def api(req: str):
    return require("harnessrunner.api", req)


def make_spec(sb: Sandbox, req: str, **overrides):
    values = {"task_id": "t-contract", "role": "executor", "harness": "claude-code", "model": None,
              "effort": None, "prompt": "Reply with OK", "agent_type": None, "output_schema": None,
              "step_file": sb.root / "step.md", "cwd": sb.cwd, "mb_path": sb.mb_path, "read_only": False,
              "network": False, "idle_timeout": None, "hard_timeout": 60, "session_id": None,
              "lane": "contract", "risk": "low"}
    values.update(overrides)
    return api(req).StepSpec(**values)


def make_runner(req: str, **kwargs):
    return api(req).Runner(**kwargs)


def wait_for(predicate, timeout: float, step: float = 0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def as_dict(result) -> dict:
    if dataclasses.is_dataclass(result):
        return dataclasses.asdict(result)
    return dict(vars(result))


class FakeClock:
    """Injected as Runner(clock=..., sleep=...): sleeping advances time without waiting."""

    def __init__(self, start: float | None = None):
        self.now = time.time() if start is None else start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeContext:
    """Records what `register(ctx)` hands to Hermes' PluginContext."""

    def __init__(self):
        self.tools: dict[str, dict] = {}
        self.cli: dict[str, dict] = {}

    def register_tool(self, name, toolset=None, schema=None, handler=None, *args, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler or kwargs.get("handler")}

    def register_cli_command(self, name, help="", setup_fn=None, handler_fn=None, description=""):
        self.cli[name] = {"setup_fn": setup_fn, "handler_fn": handler_fn}

    def __getattr__(self, name):
        if name.startswith("register_") or name in ("inject_message", "ask_choice"):
            return lambda *a, **k: None
        raise AttributeError(name)


def register(req: str) -> FakeContext:
    plugin = require("harnessrunner", req)
    if not callable(getattr(plugin, "register", None)):
        report([violation(req, "harnessrunner has no register(ctx)")])
    ctx = FakeContext()
    plugin.register(ctx)
    return ctx


def call_tool(ctx: FakeContext, name: str, args: dict) -> str:
    out = ctx.tools[name]["handler"](args)
    return out if isinstance(out, str) else json.dumps(out, default=str)


def run_cli(ctx: FakeContext, name: str, argv: list[str]) -> str:
    """Build the argparse subcommand like `hermes <name>` does and run it; returns stdout+stderr."""
    entry = ctx.cli[name]
    parser = argparse.ArgumentParser(prog="hermes " + name)
    entry["setup_fn"](parser)
    args = parser.parse_args(argv)
    handler = entry["handler_fn"] or getattr(args, "func", None)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        handler(args)
    return buf.getvalue()


def kanban_task(sb: Sandbox, title: str = "contract step"):
    """A claimed task in the sandbox kanban.db; returns (kanban_db module, conn, task id, claim_expires)."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    conn = connect()
    task_id = kanban_db.create_task(conn, title=title)
    if kanban_db.claim_task(conn, task_id, ttl_seconds=5) is None:
        raise RuntimeError("could not claim the sandbox kanban task %s" % task_id)
    expires = conn.execute("SELECT claim_expires FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
    return kanban_db, conn, task_id, expires


def diagnostics(caplog, capsys, caught, *texts) -> str:
    """Everything a warning could have gone to: log records, stdout/stderr, warnings, given texts."""
    captured = capsys.readouterr()
    parts = [caplog.text, captured.out, captured.err, *(str(w.message) for w in caught), *map(str, texts)]
    return "\n".join(parts)


def ledger_lines(sb: Sandbox) -> list[dict]:
    path = Path(sb.hermes_home) / "harness" / "ledger.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
