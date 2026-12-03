"""Private gateway admission; a ContextVar alone never proves an authenticated owner turn."""

# Hermes supplies its host modules at runtime.
# pyright: reportMissingImports=false

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .kanban import MANUAL_ASSIGNEE, KanbanGrant, _claim, _pin


@dataclass(frozen=True)
class DelegationScope:
    enabled: bool
    profile: str
    route: str
    actor: str
    board: str
    workspace: Path
    assignee: str
    pi_model: str | None = None
    board_pin: tuple[Path, int, int] | None = None


def _bound(name: str) -> str:
    from gateway import session_context as context

    reader = getattr(context, "bound_session_env", context._bound_session_value)
    value = reader(name)  # pinned host predates bound_session_env; neither reader falls back to env
    return value if isinstance(value, str) else ""


def _profile_matches(manager, runner, event, profile: str) -> bool:
    from gateway.session_identity import identity_of

    bound = _bound("HERMES_SESSION_PROFILE")
    if bound:
        return bound == profile
    # Stock omits SessionSource.profile for the primary route, but ingress pins its runtime identity.
    identity = identity_of(getattr(event, "source", None))
    return bool(identity and identity.runtime_profile == profile == runner._primary_profile_name
                and identity.runtime_home.resolve() == manager.home_path.resolve())


def _owner(manager, scope: DelegationScope) -> tuple[tuple[str, str, str], Callable[[], None]]:
    from agent.delegation_context import is_delegated_child_context
    from agent.subagent_lifecycle import get_active_subagent_parent
    from gateway.session_context import (
        _SESSION_TURN_EVENT,
        async_delivery_supported,
        bound_session_key,
    )

    if is_delegated_child_context() or not async_delivery_supported():
        raise ValueError("delegation requires an orchestrator gateway turn")
    host = getattr(manager, "_gateway_message_injector", None)
    if not host:
        raise ValueError("delegation requires a serving gateway")
    runner, parent = host[0], get_active_subagent_parent()
    route, session, event = bound_session_key(), _bound("HERMES_SESSION_ID"), _SESSION_TURN_EVENT.get()
    if (not session or route != scope.route or not _profile_matches(manager, runner, event, scope.profile)
            or _bound("HERMES_SESSION_ACTOR_ID") != scope.actor or not scope.actor
            or _bound("HERMES_CRON_SESSION") == "1"
            or event is None or getattr(event, "internal", True)
            or getattr(parent, "session_id", None) != session
            or getattr(parent, "_delegate_depth", 0) or getattr(parent, "_subagent_id", None)):
        raise ValueError("gateway owner identity is not authorized")
    state = runner._sessions.get(route)
    turn = state.turn if state is not None else None
    if turn is None or turn.running_event() is not event or turn.agent is not parent or turn.started_ts <= 0:
        raise ValueError("gateway turn is no longer active for this owner")
    actor = getattr(event, "user_id", None)
    if actor is None:
        actor = getattr(getattr(event, "source", None), "user_id", None)
    if not actor or str(actor) != scope.actor:
        raise ValueError("gateway turn has no single authenticated actor")
    profile = scope.profile

    def check_owner() -> None:
        # Stock may propagate the old turn's ContextVars to a delayed worker. Only the exact live route counts.
        if (manager._gateway_message_injector is not host or manager._cli_ref is not None
                or manager.has_tui_message_injector or not runner._running
                or runner._served_profile_for_home(manager.home_path) != profile):
            raise ValueError("Kanban owner gateway is no longer serving its profile")
        entry = runner.session_store.lookup_by_session_key(route)
        if entry is None or entry.session_key != route or entry.session_id != session:
            raise ValueError("Kanban owner session is no longer current at its route")

    check_owner()
    return (profile, route, session), check_owner


def harness_delegate_kanban(args: dict, *, manager, scope: DelegationScope) -> KanbanGrant:
    """Admit only board/task_id/backend; return a private one-use grant, never a caller capability.

    Only the opt-in composition root exposes this admission. The reserved non-profile lane
    prevents stock recovery from ever spawning its cards.
    """
    if (scope.enabled is not True or not scope.profile or not scope.route or not scope.board
            or scope.assignee != MANUAL_ASSIGNEE or scope.profile == MANUAL_ASSIGNEE
            or not isinstance(args, dict) or set(args) != {"board", "task_id", "backend"}
            or any(not isinstance(value, str) or not value.strip() for value in args.values())
            or args["board"] != scope.board or args["backend"] not in ("pi", "claude-code")):
        raise ValueError("Kanban delegation is disabled or outside the configured scope")
    owner, owner_guard = _owner(manager, scope)
    from hermes_cli import kanban_db_dispatch as dispatch

    predicate = dispatch._profile_exists_fn()
    if predicate is None or predicate(MANUAL_ASSIGNEE) is not False:
        raise ValueError("stock dispatcher cannot prove the manual lane is nonspawnable")
    workspace = scope.workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("configured workspace is unavailable")
    model = scope.pi_model if args["backend"] == "pi" else None
    if args["backend"] == "pi" and (not model or "/" not in model):
        raise ValueError("Pi delegation requires a trusted provider/id model")
    pin = scope.board_pin if scope.board_pin is not None else _pin(scope.board)
    return _claim(scope.board, args["task_id"], args["backend"], workspace, scope.assignee, owner,
                  owner_guard=owner_guard, pin=pin, model=model)
