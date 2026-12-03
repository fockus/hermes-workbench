"""At-most-once attempts from the serving gateway, never from cron or CLI."""

# Hermes supplies its host modules at runtime, outside the Workbench project.
# pyright: reportMissingImports=false

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable

from . import escalation
from .escalation import Binding, Incident
from .store import Store

log = logging.getLogger(__name__)


def _status_text(item: Incident) -> str:
    worker = re.sub(r"[^a-zA-Z0-9._:-]", "_", item.binding.worker)[:80]
    return f"[kanban heartbeat] worker status unconfirmed for {worker}, incident {item.incident}"


def consume(store: Store, *, profile: str, now: float, owner_of: Callable[[str], str | None],
            pending: Callable[[str], bool], inject: Callable[..., bool], probe_worker: Callable[[Binding], bool],
            current: Callable[[Binding], bool | None]):
    for item in escalation.active(store, profile):
        if item.phase not in ("worker_pending", "wake_pending") or now - item.changed >= escalation.WINDOW:
            continue
        route = item.binding.route
        if not escalation.fresh(store, item, now=now):
            continue
        if owner_of(route) != item.binding.owner_session:
            escalation.move(store, item, "notify", now, reason="orchestrator route unavailable")
            continue
        if not _verify_backend(store, item, now, current):
            continue
        if item.phase == "worker_pending":
            request = escalation.move(store, item, "worker_sending", now)
            if not request or not escalation.fresh(store, request, now=now):
                continue
            try:
                accepted = probe_worker(request.binding)
            except Exception:  # noqa: BLE001 - never retry an uncertain external delivery
                log.warning("heartbeat worker status outcome ambiguous")
                continue
            item = escalation.move(store, request, "worker_wait" if accepted else "wake_pending", now,
                                   reason="" if accepted else "worker status transport unavailable")
            if not item or accepted:
                continue
        wake = escalation.move(store, item, "wake_sending", now)
        if not wake or not escalation.fresh(store, wake, now=now):
            continue
        if not _verify_backend(store, wake, now, current):
            continue
        if owner_of(route) != wake.binding.owner_session:
            escalation.move(store, wake, "notify", now, reason="orchestrator route unavailable")
            continue
        content = _status_text(wake)
        try:
            if pending(route):
                escalation.move(store, wake, "wake_pending", item.changed, reason="owner awaiting approval")
                continue
            scheduled = inject(content=content, session_key=route)
        except Exception:  # noqa: BLE001 - never retry an uncertain external delivery
            log.warning("heartbeat wake outcome ambiguous")
            continue
        escalation.move(store, wake, "scheduled" if scheduled else "notify", now,
                        reason=None if scheduled else "orchestrator wake unavailable")


def _verify_backend(store, item, now, current):
    match = current(item.binding)
    if match is not True:
        escalation.move(store, item, "notify" if match is None else "resolved", now,
                        reason="backend start receipt no longer verifiable")
    return match is True


def _serving(manager):
    host = getattr(manager, "_gateway_message_injector", None)
    if manager is None or not host or manager._cli_ref is not None or manager.has_tui_message_injector:
        return None
    runner = host[0]
    served = getattr(runner, "_served_profile_for_home", None)
    if not callable(served) or not getattr(runner, "_running", False):
        return None
    profile = served(manager.home_path)
    return (host, profile) if isinstance(profile, str) and profile else None


def _owner_of(manager, host, route: str) -> str | None:
    runner = host[0]
    if manager._gateway_message_injector is not host or not runner._running:
        return None
    entry = runner.session_store.lookup_by_session_key(route)
    return entry.session_id if entry is not None and entry.session_key == route else None


def _owner(manager, session: str) -> tuple[str, str, str] | None:
    from gateway.session_context import (
        _bound_session_value,
        async_delivery_supported,
        bound_session_key,
    )

    serving = _serving(manager)
    route = bound_session_key()
    if not serving or not route or not session or not async_delivery_supported():
        return None
    host, profile = serving
    bound = _bound_session_value("HERMES_SESSION_PROFILE")
    if isinstance(bound, str) and bound and bound != profile:
        return None
    return (profile, route, session) if _owner_of(manager, host, route) == session else None


def _store() -> Store:
    from .tick import state_dir

    return Store(state_dir() / "heartbeat.db")


def dispatch(ctx, *, profile_name: str, dry_run: bool, outcome: str, **_):
    if dry_run or outcome not in {"ok", "idle"} or not profile_name:
        return
    manager = getattr(ctx, "_manager", None)
    serving = _serving(manager)
    if not serving or serving[1] != profile_name:
        return
    from tools.approval import has_blocking_approval

    from .messengers import probe_worker

    consume(_store(), profile=profile_name, now=time.time(), owner_of=lambda route: _owner_of(manager, serving[0], route),
            pending=has_blocking_approval, inject=ctx.inject_message, probe_worker=probe_worker,
            current=_backend_matches)
    from .obligation_wake import gateway_dispatch

    gateway_dispatch(ctx, serving[0], profile_name, time.time())


def harness_tracker(manager, sessions, step, *, grant=None):
    from agent.subagent_lifecycle import get_active_subagent_parent
    from gateway.session_context import _bound_session_value

    from .messengers import HarnessTracker

    if grant is not None:
        serving = _serving(manager)
        profile, route, session = grant.owner
        if (not serving or serving[1] != profile or _owner_of(manager, serving[0], route) != session
                or step.task_id != grant.step_id or step.harness != grant.backend):
            return None
        return HarnessTracker(sessions, _store(), step, grant.owner, grant=grant)
    parent = get_active_subagent_parent()
    if step.harness not in ("pi", "claude-code") or getattr(parent, "_delegate_depth", 0):
        return None
    session = getattr(parent, "session_id", "")
    if not session or session != _bound_session_value("HERMES_SESSION_ID"):
        return None
    owner = _owner(manager, session)
    return HarnessTracker(sessions, _store(), step, owner) if owner else None


def _child(ctx, session_id: str, turn_id: str) -> Binding | None:
    from agent.subagent_lifecycle import get_active_subagent_parent

    child = get_active_subagent_parent()
    worker = getattr(child, "_subagent_id", "")
    if not worker or not turn_id or getattr(child, "session_id", None) != session_id:
        return None
    owner = _owner(ctx._manager, getattr(child, "_parent_session_id", ""))
    if not owner:
        return None
    attempt = _child_attempt(owner, worker, session_id, turn_id)
    return Binding(attempt, "hermes", worker, session_id, *owner)


def _child_attempt(owner, worker, session_id, turn_id):
    return hashlib.sha256(json.dumps([*owner, worker, session_id, turn_id]).encode()).hexdigest()


def _backend_matches(binding: Binding) -> bool | None:
    if binding.backend != "hermes":
        from .messengers import harness_attempt_matches

        return harness_attempt_matches(binding)
    from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock

    with _active_subagents_lock:
        record = _active_subagents.get(binding.worker)
        if record is None:
            return None
        child = record.get("agent")
        if record.get("owner_agent_session_id") != binding.owner_session:
            return False
        session_id, turn_id = getattr(child, "session_id", ""), getattr(child, "_current_turn_id", "")
        owner = binding.profile, binding.route, binding.owner_session
        return bool(session_id == binding.worker_session and turn_id
                    and _child_attempt(owner, binding.worker, session_id, turn_id) == binding.attempt)


def child_event(ctx, kind: str, *, session_id: str = "", turn_id: str = "", **data):
    if not turn_id:
        from agent.subagent_lifecycle import get_active_subagent_parent

        turn_id = getattr(get_active_subagent_parent(), "_current_turn_id", "")
    binding = _child(ctx, session_id, turn_id)
    if binding:
        if kind == "start":
            escalation.started(_store(), binding, time.time())
        else:
            escalation.evidence(_store(), binding.attempt, time.time(), finished=kind == "finish")
        return None
    if kind == "start":
        from .obligation_wake import observe

        return _observe_wake(ctx, session_id) or observe(ctx, session_id, time.time())
    if kind == "progress":
        from .obligations import capture_progress

        capture_progress(ctx, session_id, now=time.time(), **data)
    return None


def _observe_wake(ctx, session_id: str):
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import _SESSION_TURN_EVENT

    # A descendant can inherit the gateway event without being the recipient of the wake.
    if is_delegated_child_context():
        return None
    event = _SESSION_TURN_EVENT.get()
    if not getattr(event, "internal", False) or not str(getattr(event, "text", "")).startswith("[kanban heartbeat] "):
        return None
    try:
        identity = json.loads(event.message_id or "null")
    except (TypeError, ValueError):
        return None
    if not isinstance(identity, list) or identity[:2] != ["plugin", ctx.plugin_id]:
        return None
    try:
        owner = _owner(ctx._manager, session_id)
        if owner and identity[2:3] == [owner[1]] and _mark_wake_started(owner, event.text):
            return None
    except Exception:  # noqa: BLE001 - otherwise the host swallows hook errors and permits the wake
        log.warning("heartbeat wake could not be revalidated at turn start")
    return {"action": "block", "message": "Heartbeat status request is no longer current."}


def _mark_wake_started(owner, text: str) -> bool:
    profile, route, session_id = owner
    store = _store()
    now = time.time()
    for item in escalation.active(store, profile):
        if (item.binding.route == route and item.binding.owner_session == session_id
                and item.phase in ("wake_sending", "scheduled")
                and now - item.changed < escalation.WINDOW and _status_text(item) == text
                and _backend_matches(item.binding) is True and escalation.fresh(store, item, now=now)):
            return escalation.move(store, item, "started", now) is not None
    return False
