"""Bounded one-use follow-ups; a queued injection is not a started turn."""

# Hermes supplies its host modules at runtime, outside the Workbench project.
# pyright: reportMissingImports=false

from __future__ import annotations

import logging
import re
from collections.abc import Callable

from .obligation_store import Ledger, Obligation, Owner

_PREFIX = "[heartbeat obligation] "
_HEADER = re.compile(r"\[heartbeat obligation\] ([0-9a-f]{64}) ([0-9]{1,16})")
MAX_ATTEMPTS = 3
log = logging.getLogger(__name__)


def wake_text(item: Obligation) -> str:
    return (f"{_PREFIX}{item.id} {item.version}\n"
            "Check this unfinished commitment using the original request and recorded criteria. "
            "Only continue work already authorized by the user. Do not retry launches or bypass approvals. "
            f"If you deliver a result in this chat, begin that final answer with [obligation result {item.id}].")


def is_wake(text: str) -> bool:
    return text.startswith(_PREFIX)


def wake_key(text: str) -> str | None:
    match = _HEADER.fullmatch(text.partition("\n")[0]) if is_wake(text) else None
    return match[1] if match else None


def wake_item(ledger: Ledger, text: str, now: float) -> Obligation | None:
    key = wake_key(text)
    item = ledger.get(key) if key else None
    if item is None or item.state != "reserved" or now >= item.due or text != wake_text(item):
        return None
    return item


def start(ledger: Ledger, owner: Owner, text: str, now: float, *,
          current: Callable[[Obligation], bool]) -> bool:
    from .obligation_review import card_current

    item = wake_item(ledger, text, now)
    return bool(item is not None and item.owner == owner and current(item) and card_current(item)
                and ledger.transition(item, "open", now, increment=True) is not None)


def run_due(ledger: Ledger, profile: str, now: float, *, current: Callable[[Obligation], bool],
            busy: Callable[[Obligation], bool], evaluate: Callable[[Obligation], tuple[str, tuple[str, ...]]],
            inject: Callable[[Obligation, str], bool], marked: bool = False, limit: int = 1):
    checks = 0
    for item in ledger.due(profile, now, marked=marked):
        if item.state in {"checking", "reserved"} or not current(item):
            # Ambiguous transport or a stale owner must not cause another attempt.
            ledger.transition(item, "needs_review", now)
            continue
        if busy(item) or checks >= limit:
            continue
        pending = ledger.transition(item, "checking", now)
        if pending is None:
            continue
        checks += 1
        try:
            verdict, refs = evaluate(item)
        except Exception:  # noqa: BLE001 - ambiguous provider outcomes must not retry on the next tick
            log.warning("obligation evaluation unavailable")
            verdict, refs = "unknown", ()
        if not current(item):
            ledger.transition(pending, "needs_review", now)
        elif verdict == "done" and refs and item.state != "candidate":
            ledger.transition(pending, "done", now, evidence=refs)
        elif verdict == "waiting_human":
            ledger.transition(pending, verdict, now, evidence=refs)
        elif verdict == "defer" or (verdict == "incomplete" and busy(item)):
            ledger.transition(pending, item.state, now, evidence=refs)
        elif verdict != "incomplete" or item.attempts >= MAX_ATTEMPTS:
            ledger.transition(pending, "needs_review", now, evidence=refs)
        elif reserved := ledger.transition(pending, "reserved", now, evidence=refs):
            try:
                accepted = inject(reserved, wake_text(reserved))
            except Exception:  # noqa: BLE001 - never replay an uncertain external delivery
                log.warning("obligation wake outcome ambiguous")
                continue
            if not accepted:
                ledger.transition(reserved, "needs_review", now)


def notices(ledger: Ledger, now: float):
    for item in ledger.notices(now):
        if ledger.transition(item, "notified", now):
            yield item


def _busy(runner, item, *, starting=False):
    from tools.approval import has_blocking_approval
    from tools.async_delegation import has_live_for_session

    route = item.owner.route
    return (not runner._plugin_injection_accepting() or has_blocking_approval(route)
            or has_live_for_session(session_key=route, parent_session_id=item.owner.session)
            or (not starting and runner._is_session_running(route)))


def _current(ctx, host, item):
    from .delivery import _owner_of
    from .obligations import scope

    allowed = scope(ctx)
    if (allowed is None or not allowed.allows(item.owner) or (item.board and item.board not in allowed.boards)
            or _owner_of(ctx._manager, host, item.owner.route) != item.owner.session):
        return False
    entry = host[0].session_store.lookup_by_session_key(item.owner.route)
    return (entry is not None and entry.session_id == item.owner.session and not entry.suspended
            and not entry.resume_pending and str(getattr(entry.origin, 'user_id', '') or '') == item.owner.actor)


def gateway_dispatch(ctx, host, profile: str, now: float):
    from .obligations import ledger, scope

    allowed = scope(ctx)
    if allowed is None:
        return
    from gateway.session_authorities import authority_for_home
    from hermes_cli.plugins import _plugin_home_scope

    if authority_for_home(host[0], ctx._manager.home_path) is None:
        return

    from .obligation_review import evaluate

    with _plugin_home_scope(ctx._manager.home_path):
        run_due(ledger(), profile, now, marked=True,
                current=lambda item: _current(ctx, host, item),
                busy=lambda item: _busy(host[0], item), evaluate=lambda item: evaluate(ctx, allowed, item, now=now),
                inject=lambda item, text: ctx.inject_message(content=text, session_key=item.owner.route))


def stopped(ctx, *, session_key='', invalidation_reason='', **_):
    from .delivery import _owner_of, _serving
    from .obligations import ledger

    if not invalidation_reason.startswith('stop_command') or not session_key:
        return
    serving = _serving(ctx._manager)
    if serving:
        host, profile = serving
        if session := _owner_of(ctx._manager, host, session_key):
            ledger().cancel_session(profile, session_key, session)


def observe(ctx, session_id: str, now: float):
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import _SESSION_TURN_EVENT
    from hermes_cli.plugins import _plugin_home_scope

    from .delivery import _owner, _serving
    from .obligations import ledger, plugin_event

    event = _SESSION_TURN_EVENT.get()
    text = getattr(event, 'text', '') or ''
    if is_delegated_child_context() or not getattr(event, 'internal', False) or not is_wake(text):
        return None
    try:
        serving = _serving(ctx._manager)
        owner = _owner(ctx._manager, session_id)
        if serving and owner and plugin_event(ctx, event, owner[1]):
            host = serving[0]
            actor = str(getattr(event.source, 'user_id', '') or '')
            with _plugin_home_scope(ctx._manager.home_path):
                if start(ledger(), Owner(*owner, actor), text, now, current=lambda item: (
                    _current(ctx, host, item) and not _busy(host[0], item, starting=True)
                )):
                    return None
    except Exception:  # noqa: BLE001 - otherwise a hook failure lets the stale wake reach inference
        log.warning('obligation wake could not be revalidated at turn start')
    return {'action': 'block', 'message': 'Obligation follow-up is no longer current.'}
