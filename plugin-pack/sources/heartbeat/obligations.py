"""Host-authenticated enrollment and narrowly scoped evidence lookup for obligations."""

# pyright: reportMissingImports=false

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, replace

from .obligation_evidence import Criterion
from .obligation_store import Ledger, Owner

NAME = "heartbeat_obligation"
log = logging.getLogger(__name__)
ID = re.compile(r"[0-9a-f]{64}")
SLUG = re.compile(r"[a-z0-9][a-z0-9_.-]{0,79}")
_REQUEST = re.compile(r"\b(please|fix|implement|deliver|send|verify|сделай|проверь|исправь|пришли|реализуй)\b", re.IGNORECASE)
_PROMISE = re.compile(r"\b(i (?:will|’ll|'ll)|i am still|not (?:yet )?(?:done|finished)|ещ[ёе] не готово|продолжу|проверю|доделаю)\b", re.IGNORECASE)
SCHEMA = {
    "name": NAME,
    "description": "Record an accepted user's unfinished commitment and its immutable completion criteria. "
                   "Use register before promising later work; use read during a heartbeat follow-up to retrieve "
                   "criteria. Use review for the actual quality of an answer and delivery with the label "
                   "same-session-result for a requested saved message. Never use to schedule side effects "
                   "not authorized by the original user.",
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["register", "read", "approve", "cancel"]},
        "id": {"type": "string"}, "slot": {"type": "string"},
        "board": {"type": "string"}, "task": {"type": "string"},
        "criteria": {"type": "array", "maxItems": 8, "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["delivery", "review", "approval", "check"]},
            "label": {"type": "string"}, "version": {"type": "string"}}, "required": ["kind", "label"],
            "additionalProperties": False}},
    }, "required": ["action"], "additionalProperties": False},
}


@dataclass(frozen=True)
class Scope:
    routes: dict[str, frozenset[str]]
    boards: frozenset[str]
    share_excerpt: bool

    def allows(self, owner: Owner) -> bool:
        return owner.actor in self.routes.get(owner.route, frozenset())


def scope(ctx) -> Scope | None:
    from hermes_cli.plugins import _plugin_home_scope

    with _plugin_home_scope(ctx._manager.home_path):
        raw = ctx.get_config("obligation_followup")
    if not isinstance(raw, dict) or raw.get("enabled") is not True:
        return None
    routes, boards = raw.get("routes"), raw.get("boards", [])
    if (not isinstance(routes, dict) or not routes or not isinstance(boards, list)
            or any(not isinstance(board, str) or not SLUG.fullmatch(board) for board in boards)):
        return None
    if any(not isinstance(key, str) or not key or not isinstance(values, list) or not values
           or any(not isinstance(v, str) or not v.strip() for v in values) for key, values in routes.items()):
        return None
    return Scope({key: frozenset(values) for key, values in routes.items()}, frozenset(boards),
                 raw.get("share_excerpt_with_deepseek") is True)


def ledger() -> Ledger:
    from .tick import state_dir

    return Ledger(state_dir() / "heartbeat.db")


def _bound(name):
    from gateway.session_context import _bound_session_value

    return _bound_session_value(name)


def active_owner(ctx, allowed: Scope):
    from agent.delegation_context import is_delegated_child_context
    from agent.subagent_lifecycle import get_active_subagent_parent
    from gateway.run import _AGENT_PENDING_SENTINEL
    from gateway.session_context import (
        _SESSION_TURN_EVENT,
        async_delivery_supported,
        bound_session_key,
    )
    from gateway.session_identity import identity_of
    from gateway.session_ingress import executing_admission
    from run_agent import AIAgent

    from . import delivery

    serving = delivery._serving(ctx._manager)
    if not serving or not async_delivery_supported() or is_delegated_child_context():
        return None
    (runner, *_), profile = serving
    route, session, actor = bound_session_key(), _bound("HERMES_SESSION_ID"), _bound("HERMES_SESSION_ACTOR_ID")
    event, parent = _SESSION_TURN_EVENT.get(), get_active_subagent_parent()
    if (not all(isinstance(v, str) and v for v in (route, session, actor)) or _bound("HERMES_CRON_SESSION") == "1"
            or getattr(event, "internal", True) or not getattr(event, "_heartbeat_execution_started", False)
            or not isinstance(parent, AIAgent) or getattr(parent, "session_id", None) != session
            or getattr(parent, "_delegate_depth", 0) or getattr(parent, "_subagent_id", None)):
        return None
    owner = Owner(profile, route, session, actor)
    identity = identity_of(event.source)
    if (not allowed.allows(owner) or identity is None or identity.runtime_profile != profile
            or identity.runtime_home.resolve() != ctx._manager.home_path.resolve()
            or str(event.user_id or event.source.user_id or "") != actor):
        return None
    state = runner._sessions.get(route)
    turn = state.turn if state is not None else None
    if turn is None or turn.running_event() is not event or turn.started_ts <= 0:
        return None
    # The FIFO may still hold its setup sentinel when the stock worker reaches its first tool.
    if turn.agent is not parent and not (turn.agent is _AGENT_PENDING_SENTINEL and executing_admission.get()):
        return None
    source = getattr(event, "message_id", None)
    if source and delivery._owner_of(ctx._manager, serving[0], route) == session:
        return owner, str(source), str(event.text or "")
    return None


def card_snapshot(board: str, task: str, owner: Owner, pin: str = ""):
    from hermes_cli import kanban_db as kb

    from .tick import _open_board

    def identity():
        path = kb.kanban_db_path(board=board).resolve(strict=True)
        stat = path.stat()
        return path, f"{stat.st_dev}:{stat.st_ino}"

    expected = identity()
    if pin and pin != expected[1]:
        return None
    with _open_board(board) as conn:
        if (conn is None or identity() != expected
                or conn.execute("PRAGMA database_list").fetchone()[2] != str(expected[0])):
            return None
        conn.execute("BEGIN")
        card = kb.get_task(conn, task)
        if card is None or card.session_id != owner.session:
            return None
        events = kb.list_events(conn, task)
        return (expected[1], card, events) if identity() == expected else None


def _register(allowed: Scope, owner: Owner, source: str, args: dict):
    if set(args) - {"action", "slot", "criteria", "board", "task"} or not isinstance(args.get("criteria"), list):
        raise ValueError("invalid obligation")
    slot, board, task = (args.get(key, "") for key in ("slot", "board", "task"))
    if (not all(isinstance(part, str) for part in (slot, board, task)) or not SLUG.fullmatch(slot)
            or bool(board) != bool(task) or not 1 <= len(args["criteria"]) <= 8):
        raise ValueError("invalid obligation identity")
    criteria = tuple(Criterion(**item) for item in args["criteria"])
    pin = ""
    if board:
        if board not in allowed.boards or not isinstance(task, str) or not SLUG.fullmatch(task):
            raise ValueError("Kanban card not authorized")
        snapshot = card_snapshot(board, task, owner)
        if not snapshot:
            raise ValueError("Kanban card has no verified owner")
        pin = snapshot[0]
    for item in criteria:
        if item.kind == "check" and (not board or item.label != "kanban-pr"
                                      or not re.fullmatch(r"[0-9a-f]{40}", item.version)):
            raise ValueError("the only supported artifact check is a Kanban exact-head PR receipt")
        if item.kind == "delivery" and item.label != "same-session-result":
            raise ValueError("unsupported delivery criterion")
    return ledger().register(owner=owner, source=source, slot=slot, criteria=criteria, now=time.time(),
                             board=board, task=task, board_identity=pin)


def _item_output(item):
    return {"id": item.id, "status": item.state, "criteria": [asdict(c) for c in item.criteria],
            "board": item.board, "task": item.task, "result_marker": f"[obligation result {item.id}]"}


def _tool(ctx, args: dict):
    allowed = scope(ctx)
    if allowed is None:
        return {"error": "obligation controls are disabled"}
    active = active_owner(ctx, allowed)
    action = args.get("action")
    if action == "register" and active:
        return _item_output(_register(allowed, active[0], active[1], args))
    key = args.get("id")
    if not isinstance(key, str) or not ID.fullmatch(key) or set(args) != {"action", "id"}:
        raise ValueError("invalid obligation reference")
    db = ledger()
    item = db.get(key)
    if item is None or not allowed.allows(item.owner):
        raise ValueError("obligation unavailable")
    if action == "read" and (active and active[0] == item.owner or _started_owner(ctx, item)):
        return _item_output(item)
    if not active or active[0] != item.owner or action not in {"approve", "cancel"}:
        raise ValueError("unauthorized action")
    if (action == "approve" and item.state != "waiting_human") or item.state in {"done", "cancelled"}:
        raise ValueError("action not applicable")
    if active[2].strip() != f"obligation {action} {key}":
        raise ValueError("this action requires an explicit command from the owner")
    state = "cancelled" if action == "cancel" else "open"
    refs = item.evidence + (f"approval:{active[1]}",) if action == "approve" else ()
    updated = db.transition(item, state, time.time(), evidence=refs)
    return {"status": updated.state if updated else "changed"}


def _started_owner(ctx, item):
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import _SESSION_TURN_EVENT, bound_session_key

    from . import delivery
    from .obligation_wake import wake_text

    event = _SESSION_TURN_EVENT.get()
    serving = delivery._serving(ctx._manager)
    return (not is_delegated_child_context() and serving and serving[1] == item.owner.profile
            and bound_session_key() == item.owner.route and _bound("HERMES_SESSION_ID") == item.owner.session
            and delivery._owner_of(ctx._manager, serving[0], item.owner.route) == item.owner.session
            and item.state == "open" and getattr(event, "internal", False)
            and getattr(event, "text", None) == wake_text(replace(item, version=item.version - 1))
            and plugin_event(ctx, event, item.owner.route))


def plugin_event(ctx, event, route: str) -> bool:
    try:
        receipt = json.loads(event.message_id or "null")
    except (AttributeError, TypeError, ValueError):
        return False
    return isinstance(receipt, list) and receipt[:3] == ["plugin", ctx.plugin_id, route]


def tool(ctx, args):
    try:
        return json.dumps(_tool(ctx, args))
    except (AttributeError, KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return json.dumps({"error": "obligation request refused"})


def _verified_mutation(tool_name, status, result) -> bool:
    if status != "ok" or tool_name not in {"write_file", "patch"}:
        return False
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("error"):
        return False
    if tool_name == "write_file":
        return data.get("verified") is True
    return (data.get("success") is True and not data.get("no_change")
            and any(isinstance(data.get(key), list) and data[key]
                    for key in ("files_modified", "files_created", "files_deleted")))


def capture_progress(ctx, session_id, *, now, tool_name="", status="", result=None, **_):
    if not _verified_mutation(tool_name, status, result) or (allowed := scope(ctx)) is None:
        return
    db = ledger()
    if active := active_owner(ctx, allowed):
        owner, source, _ = active
        if owner.session == session_id:
            db.record_progress(owner, now, source=source)
        return

    from gateway.session_context import _SESSION_TURN_EVENT

    from .obligation_wake import wake_key

    event = _SESSION_TURN_EVENT.get()
    key = wake_key(getattr(event, "text", "") or "") if getattr(event, "internal", False) else None
    if (key and (item := db.get(key)) and item.owner.session == session_id and allowed.allows(item.owner)
            and (not item.board or item.board in allowed.boards) and _started_owner(ctx, item)):
        db.record_progress(item.owner, now, started=item)


def capture(ctx, session_id: str, response: str) -> None:
    allowed = scope(ctx)
    if allowed is None or not response or not _PROMISE.search(response[:2000]):
        return
    active = active_owner(ctx, allowed)
    if not active or active[0].session != session_id or not _REQUEST.search(active[2][:1000]):
        return
    db = ledger()
    if not db.registered(active[0], active[1]):
        db.register(owner=active[0], source=active[1], slot="unregistered-promise", now=time.time(), candidate=True,
                    criteria=(Criterion("review", "Fulfil the explicit original request."),))
