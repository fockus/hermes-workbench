# Frozen copy of keep-going/__init__.py at commit 3005329 (before the progress watchdog), the reference
# for tests/test_keep_going_compat.py. Never edit: it is what "watchdog off" must stay identical to.
"""keep-going: don't let a turn end while the agent's own todo list has open items and keeps moving.

Mid-turn, after file edits, the stock ``pre_verify`` stop gate continues the turn. When the turn ends
anyway (no edits, or the gate's own nudge budget is spent), ``post_llm_call`` queues one continuation
message. Both stop when the answer asks the user something or reports a blocker, after MAX_IDLE
continuations without a todo revision change, and after MAX_PER_MESSAGE per real user message.
"""
from __future__ import annotations

import json
import logging
import re
import threading

logger = logging.getLogger(__name__)

PREFIX = "[keep-going]"
MAX_IDLE = 3
MAX_PER_MESSAGE = 10
TODO_TOOLS = frozenset({"todo_list", "todo"})
OPEN = ("pending", "in_progress")
_STOP = re.compile(
    r"\?\s*$|\bblocked\b|\bneed (your|a) decision\b|заблокирован|нужн[оа] (тво[её]|ваше) решение|жду (ответа|решения|подтверждения)",
    re.IGNORECASE,
)

_lock = threading.Lock()
_sessions: dict[str, dict] = {}  # ponytail: one small entry per session for the gateway's lifetime
_children: set[str] = set()


def _state(session_id: str) -> dict:
    return _sessions.setdefault(session_id, {"open": [], "revision": None, "nudged": object(), "idle": 0, "count": 0})


def _on_user_turn(*, session_id="", user_message="", parent_session_id="", **kwargs):
    with _lock:
        if parent_session_id:
            _children.add(session_id)
            return
        if not str(user_message or "").startswith(PREFIX):
            st = _state(session_id)
            st["idle"] = st["count"] = 0


def _on_tool(*, tool_name="", result="", session_id="", **kwargs):
    if tool_name not in TODO_TOOLS:
        return
    try:
        data = json.loads(result)
        todos = data["todos"]
    except (TypeError, ValueError, KeyError):
        return
    with _lock:
        st = _state(session_id)
        st["open"] = [t.get("content", "") for t in todos if isinstance(t, dict) and t.get("status") in OPEN]
        st["revision"] = data.get("revision")


def _continuation(session_id: str, answer) -> str | None:
    """The continuation message, or None when the turn should end. Counts the continuation it grants."""
    with _lock:
        if session_id in _children or session_id not in _sessions:
            return None
        st = _sessions[session_id]
        if not st["open"] or _STOP.search(str(answer or "")[-300:]):
            return None
        st["idle"] = 0 if st["revision"] != st["nudged"] else st["idle"] + 1
        if st["idle"] > MAX_IDLE or st["count"] >= MAX_PER_MESSAGE:
            return None
        st["nudged"], st["count"] = st["revision"], st["count"] + 1
        items = "\n".join(f"- [ ] {item}" for item in st["open"])
    return (f"{PREFIX} Your todo list still has open items:\n{items}\n"
            "Continue working on them now. If you are blocked or need a decision from the user, say so and stop; "
            "mark an item cancelled if it is no longer needed.")


def _on_verify(*, session_id="", final_response="", **kwargs):
    message = _continuation(session_id, final_response)
    return {"action": "continue", "message": message} if message else None


def register(ctx):
    def on_turn_end(*, session_id="", assistant_response="", **kwargs):
        message = _continuation(session_id, assistant_response)
        if message and not ctx.inject_message(message):
            logger.warning("keep-going: continuation not delivered; set "
                           "plugins.entries.keep-going.settings.allow_gateway_injection: true")

    ctx.register_hook("pre_llm_call", _on_user_turn)
    ctx.register_hook("post_tool_call", _on_tool)
    ctx.register_hook("pre_verify", _on_verify)
    ctx.register_hook("post_llm_call", on_turn_end)
