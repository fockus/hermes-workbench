"""Stock Hermes call sequences the contract checkers replay (see sa_contract_harness for the rules)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sa_contract_harness import CFG, Surface


# ── stock Hermes call sequences ─────────────────────────────────────────────


@dataclass
class Call:
    action: str | None
    message: str | None
    args: dict


def pre_tool_call(s: Surface, tool: str, args: dict, session: str, turn: str = "t0") -> Call:
    """Merge ``pre_tool_call`` results the way Hermes does: modify accumulates, block wins."""
    merged, action, message = dict(args), None, None
    for result in s.fire("pre_tool_call", tool_name=tool, args=dict(args), session_id=session,
                         task_id=session, turn_id=turn, tool_call_id="call-%s" % tool):
        if not isinstance(result, dict):
            continue
        if result.get("action") == "modify" and isinstance(result.get("args"), dict):
            merged = {**merged, **result["args"]}
        elif result.get("action") == "block" and result.get("message") and action is None:
            action, message = "block", result["message"]
    return Call(action, message, merged)


def llm_context(s: Surface, session: str, message: str = "hello", first: bool = False) -> str:
    parts = []
    for result in s.fire("pre_llm_call", session_id=session, user_message=message,
                         conversation_history=[], is_first_turn=first, model="m", platform="cli"):
        parts.append(result.get("context", "") if isinstance(result, dict) else str(result))
    return "\n".join(p for p in parts if p)


@dataclass
class Spawn:
    session: str
    sid: str
    task: dict
    route: dict
    call: Call


def spawn(s: Surface, req: str, parent: str, goal: str, sid: str, *, start: bool = True,
          **task: Any) -> Spawn:
    """delegate_task as stock runs it; route_task may raise DelegationRouteError to the caller."""
    call = pre_tool_call(s, "delegate_task", {"tasks": [{"goal": goal, **task}]}, parent)
    if call.action == "block":
        return Spawn("", sid, {}, {}, call)
    final = dict(call.args["tasks"][0])
    route = _route(s, req, parent, final)
    child = "child-%s" % sid
    if start:
        s.fire("subagent_start", parent_session_id=parent, parent_turn_id="t0", parent_subagent_id=None,
               child_session_id=child, child_subagent_id=sid, child_role=final.get("role") or "leaf",
               child_goal=goal)
    # the call's end: stock hands its result to transform_tool_result, which frees a slot no child took
    s.fire("transform_tool_result", tool_name="delegate_task", args={"tasks": [final]}, result='{"results": []}',
           session_id=parent, task_id=parent, turn_id="t0", tool_call_id="call-delegate_task", duration_ms=1)
    return Spawn(child, sid, final, route, call)


def _route(s: Surface, req: str, parent: str, task: dict) -> dict:
    """route_task as stock calls it (tools/delegate_tool_routes.py ``_route_one``): the task's index in the payload,
    inside the parent's turn (agent/turn_facade.py binds it as the active subagent parent)."""
    from types import SimpleNamespace

    from agent.subagent_lifecycle import bind_subagent_parent

    agent = SimpleNamespace(session_id=parent, _current_turn_id="t0", provider="anthropic")
    with bind_subagent_parent(agent):
        return s.provider(req).route_task({**task, "index": 0}, CFG) or {}


def stop(s: Surface, parent: str, child: Spawn, summary: str = "done") -> None:
    s.fire("subagent_stop", parent_session_id=parent, parent_turn_id="t0", child_session_id=child.session,
           child_role=child.task.get("role") or "leaf", child_summary=summary, child_status="completed",
           tool_call_history=[], duration_ms=10)


class DelegateRecorder:
    """Stands in for stock ``delegate_task`` (the external boundary deliveries go through)."""

    def __init__(self, monkeypatch):
        import tools.delegate_tool as dt

        self.calls: list[dict] = []
        monkeypatch.setattr(dt, "delegate_task", self)

    def __call__(self, *args: Any, **kw: Any) -> str:
        self.calls.append(kw)
        return '{"status": "ok"}'

    def to(self, sid: str) -> list[dict]:
        return [c for c in self.calls if c.get("subagent_id") == sid]


def db_text(path: Path) -> list[str]:
    """Every row of every table of a SQLite file, as text (empty when the file is absent)."""
    if not path.is_file():
        return []
    with sqlite3.connect(str(path)) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return [" ".join(map(str, row)) for t in tables for row in conn.execute('SELECT * FROM "%s"' % t)]


def kanban_text() -> list[str]:
    from hermes_cli.kanban_db import kanban_db_path

    return db_text(kanban_db_path())
