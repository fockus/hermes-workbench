"""Native Hermes authority for tool surfaces and delegated-session identity."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from pathlib import Path

from . import peek

log = logging.getLogger(__name__)
DEFAULT_PLATFORMS = frozenset({"local", "tui"})


def tool_settings(ctx) -> tuple[frozenset[str], bool]:
    getter = getattr(ctx, "get_config", None)
    if not callable(getter):
        return DEFAULT_PLATFORMS, False
    try:
        raw = getter("tools", None)
    except Exception:
        log.debug("agents-board: tools: expected a readable mapping")
        return frozenset(), False
    if raw is None:
        return DEFAULT_PLATFORMS, False
    if not isinstance(raw, dict):
        log.debug("agents-board: tools: expected a mapping")
        return frozenset(), False
    platforms = raw.get("enabled_platforms", DEFAULT_PLATFORMS)
    if "enabled_platforms" in raw:
        if not isinstance(platforms, (list, tuple)):
            log.debug("agents-board: tools.enabled_platforms: expected a list of platform names")
            platforms = ()
        else:
            valid = []
            for index, name in enumerate(platforms):
                if isinstance(name, str) and name.strip():
                    valid.append(surface_key(name))
                else:
                    log.debug("agents-board: tools.enabled_platforms[%d]: expected a platform name string", index)
            platforms = valid
    cross = raw.get("allow_cross_inbox", False)
    if not isinstance(cross, bool):
        log.debug("agents-board: tools.allow_cross_inbox: expected a boolean")
    return frozenset(platforms), cross is True


def surface_key(platform: str) -> str:
    platform = platform.strip().lower()
    return "local" if platform == "cli" else platform


def child_inbox(home: Path, subagent_id: str, session_id: str = "") -> tuple[str, str]:
    """Get the live destination from Hermes, not from externally editable board fields.

    The stable child id is the primary key; after a compression rotation the board may not
    know the child's *current* session id yet, so the live registry is also matched by the
    session id the caller addressed. An id that matches neither is an explicit
    ``route_unconfirmed`` — never a silent write into the sender's own spool.
    """
    live = sys.modules.get("tools.delegate_tool_registry")
    lock = getattr(live, "_active_subagents_lock", None)
    records = getattr(live, "_active_subagents", None)
    if lock is not None and isinstance(records, dict):
        with lock:
            record = records.get(subagent_id) or {}
            if not record and session_id:
                for candidate in records.values():
                    agent = candidate.get("agent") if isinstance(candidate, dict) else None
                    if getattr(agent, "session_id", None) == session_id:
                        record = candidate
                        break
            child = record.get("agent") if isinstance(record, dict) else None
            route = getattr(child, "_delegate_profile_home", None)
            sid = getattr(child, "session_id", None)
            if isinstance(sid, str) and sid and hasattr(child, "_delegate_profile_home"):
                if route is None or Path(route).resolve() == home.resolve():
                    return sid, ""
                return "", "cross_profile_recipient"
            return "", "route_unconfirmed"
    return "", "recipient_profile_unverified"


def stored_child_id(home: Path, session_id: str) -> tuple[str, str]:
    """Read the child's stable id and spawning session from the native persisted metadata."""
    if not session_id:
        return "", ""
    connection = peek.open_state_db(home)
    if connection is None:
        return "", ""
    try:
        row = connection.execute(
            "SELECT substr(model_config, 1, 16384) FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        data = json.loads(row[0]) if row and row[0] else None
        if isinstance(data, dict):
            child, parent = data.get("_subagent_id"), data.get("_delegate_from")
            if isinstance(child, str) and isinstance(parent, str):
                return child, parent
    except (sqlite3.Error, ValueError, TypeError):
        log.debug("agents-board: child identity unavailable")
    finally:
        connection.close()
    return "", ""
