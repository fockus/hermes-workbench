"""Opt-in public composition. Authority comes only from profile config and an active gateway turn."""

# pyright: reportMissingImports=false

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from .api import StepSpec
from .kanban import MANUAL_ASSIGNEE, KanbanGrant, _pin
from .kanban_gateway import DelegationScope, harness_delegate_kanban

if TYPE_CHECKING:
    from hermes_cli.plugins import PluginContext

logger = logging.getLogger(__name__)
NAME = "harness_delegate_kanban"
HARD_TIMEOUT = 3600
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:/-]*")
SCHEMA = {
    "name": NAME,
    "description": "Explicitly dispatch one ready manual-lane Kanban card to Pi or Claude. "
                   "Dispatched is not proof of process start; completion requires orchestrator review.",
    "parameters": {"type": "object", "properties": {
        "board": {"type": "string"}, "task_id": {"type": "string"},
        "backend": {"type": "string", "enum": ["pi", "claude-code"]}},
        "required": ["board", "task_id", "backend"], "additionalProperties": False},
}


def _scope(ctx: PluginContext) -> DelegationScope | None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.plugins import _plugin_home_scope

    try:
        with _plugin_home_scope(ctx._manager.home_path):
            value = ctx.get_config("kanban_delegation")
            keys = {"enabled", "profile", "route", "actor", "board", "workspace", "pi_model"}
            if (not isinstance(value, dict) or set(value) != keys or value["enabled"] is not True
                    or any(not isinstance(value[k], str) or not value[k].strip() for k in keys - {"enabled"})
                    or not MODEL.fullmatch(value["pi_model"])
                    or kb._normalize_board_slug(value["board"]) != value["board"]
                    or value["profile"] == MANUAL_ASSIGNEE):
                return None
            workspace = Path(value["workspace"])
            if not workspace.is_absolute():
                return None
            workspace = workspace.resolve(strict=True)
            if not workspace.is_dir() or not (workspace / ".memory-bank").is_dir():
                return None
            return DelegationScope(True, value["profile"], value["route"], value["actor"], value["board"],
                                   workspace, MANUAL_ASSIGNEE, value["pi_model"], _pin(value["board"]))
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _release(grant: KanbanGrant) -> None:
    try:
        grant.release_unstarted()
    except (OSError, ValueError, sqlite3.Error):
        # A replaced/expired claim belongs to recovery, never to this old caller.
        logger.warning("Kanban unstarted reservation could not be released")


def _step(grant: KanbanGrant) -> StepSpec:
    from .store import harness_dir

    path = harness_dir("kanban") / (grant.step_id + ".md")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write("Kanban harness attempt; explicit orchestrator review required.\n")
    return StepSpec(task_id=grant.step_id, role="executor", harness=cast(Literal["pi", "claude-code"], grant.backend),
                    model=grant.model, effort=None, prompt=grant.prompt, agent_type=None, output_schema=None,
                    step_file=path, cwd=grant.workspace, mb_path=grant.workspace / ".memory-bank", read_only=False,
                    idle_timeout=0, hard_timeout=HARD_TIMEOUT, session_id=None, lane=MANUAL_ASSIGNEE, risk="low")


def _dispatch(grant: KanbanGrant) -> dict:
    from tools.async_delegation import dispatch_async_delegation

    from .runner import Runner

    step, runner = _step(grant), Runner()

    def work() -> dict:
        try:
            result = runner.run_step(step, _kanban=grant)
            return {"status": "completed" if result.exit_status == 0 else "error",
                    "summary": f"Harness attempt ended (exit {result.exit_status}); "
                               f"explicit Kanban review required. Step {step.task_id}"}
        finally:
            _release(grant)

    def stop() -> None:
        grant.cancel()  # also fences a stop while queued or preparing, before Runner has an active step
        try:
            runner.stop(step.task_id)
        except ValueError:
            return

    # Stock work accounting and exact-parent completion, not the delegate_task auto-resume path.
    # No progress_fn: silence must not enable the stock stale monitor's interrupt/retry policy.
    return dispatch_async_delegation(goal="Explicit Kanban harness attempt", context=None, toolsets=None,
                                     role="executor", model=None, session_key=grant.owner[1],
                                     parent_session_id=grant.owner[2], runner=work, interrupt_fn=stop)


def registration(ctx: PluginContext) -> dict | None:
    initial = _scope(ctx)
    if initial is None:
        return None

    def handler(args: dict) -> str:
        from hermes_cli.plugins import _plugin_home_scope

        grant = None
        try:
            with _plugin_home_scope(ctx._manager.home_path):
                scope = _scope(ctx)
                if scope is None or scope.board != initial.board or scope.board_pin != initial.board_pin:
                    raise ValueError("delegation scope is disabled or changed")
                grant = harness_delegate_kanban(args, manager=ctx._manager, scope=scope)
                handle = _dispatch(grant)
                if handle.get("status") != "dispatched":
                    grant.cancel()
                    _release(grant)
                    return json.dumps({"status": "rejected", "error": "Kanban delegation was not scheduled"})
                return json.dumps({"status": "dispatched", "delegation_id": handle["delegation_id"],
                                   "step_id": grant.step_id})
        except Exception:  # noqa: BLE001 - never expose host exceptions or private claim details to the caller
            if grant is not None:
                grant.cancel()
                _release(grant)
            return json.dumps({"error": "Kanban delegation denied"})

    return {"name": NAME, "toolset": "harness", "schema": SCHEMA, "handler": handler}
