"""Stock-order helpers for the track A integration tests: every hook fires in STOCK Hermes order. A parent's
turn runs under stock ``bind_subagent_parent`` (agent/turn_facade.py:144); its pre_tool_call on delegate_task
comes first, then route_task, then ``subagent_start`` inside ``_build_child_agent`` (tools/delegate_tool.py:
378-386) — BEFORE stock sets ``child._delegate_output_schema`` (:526) and BEFORE ``_register_child`` puts the
child into the live registry (tools/delegate_tool_child_run.py:440). Children of one call are built in task
order (tools/delegate_tool.py:503-509)."""

from __future__ import annotations

import json
import types
import weakref
from types import SimpleNamespace

from sa_phase1 import Parent, credentials

EDIT = {"path": "README.md", "content": "x"}
SCHEMA = {"type": "object", "properties": {"items": {"type": "array"}}}
LONG_JSON = json.dumps({"items": ["x" * 50 for _ in range(10)]}, indent=1)
LONG_TEXT = "Findings.\n\n" + "A long paragraph. " * 200


class Main(Parent):
    """A main agent as stock binds it for its turn, with the session store its children write to."""

    def __init__(self, session_id, db_path):
        super().__init__(session_id)
        self._session_db = SimpleNamespace(db_path=str(db_path))
        self.model, self.base_url, self.api_key, self.api_mode = "some-model", "", "test-key", None


def spawn(h, monkeypatch, parent, goal, sid, turn="t1", **task):
    """pre_tool_call, route_task and subagent_start in the parent's bound turn; only afterwards the schema
    lands on the child and _register_child records it in the live registry."""
    import tools.delegate_tool_registry as registry
    from agent.subagent_lifecycle import bind_subagent_parent

    with bind_subagent_parent(parent):
        out = h.spawn(parent.session_id, goal, sid, turn, **task)
    child = types.SimpleNamespace(session_id=out.session, _delegate_output_schema=task.get("output_schema"),
                                  _delegate_parent_ref=weakref.ref(parent))
    monkeypatch.setitem(registry._active_subagents, sid, {"agent": child})
    return out


def stop(h, parent, sid):
    import tools.delegate_tool_registry as registry

    registry._active_subagents.pop(sid, None)  # stock unregisters a finished child
    h.stop(parent.session_id, sid)


def answer_of(h, session, text):
    return [r for r in h.fire("transform_llm_output", response_text=text, session_id=session, model="m",
                              platform="cli") if isinstance(r, str)]


class _Child:
    """The stubbed execution boundary of stock child construction: ``run_agent.AIAgent`` records its kwargs."""

    built = 0

    def __init__(self, **kw):
        _Child.built += 1
        self.kw = kw
        self.session_id = kw.get("session_id") or "child-built-%d" % _Child.built
        self.model, self.provider = kw.get("model"), kw.get("provider")
        self._session_init_model_config = None
        self._session_db, self._persist_disabled = None, True  # no transcript row: nothing runs
        self._parent_session_id = kw.get("parent_session_id")

    def close(self):
        pass


def delegate(h, monkeypatch, parent, args, turn="t1"):
    """One model-issued delegate_task call as STOCK runs it: the merged pre_tool_call directive (a block is the
    tool result), then the real ``tools.delegate_tool.delegate_task`` — task normalization, route resolution
    through the active provider, refused routes skipped, children built in order with stock firing
    ``subagent_start`` — with only the child agent (``run_agent.AIAgent``) and the batch runner stubbed.
    Returns ``.blocked``, ``.args`` (what stock ran), ``.result``, and per started child in start order
    ``.sessions``, ``.ids`` (stock subagent ids) and ``.index`` (its task's position, from stock's id)."""
    import run_agent
    import tools.delegate_tool as dt
    from agent.subagent_lifecycle import bind_subagent_parent

    import tools.delegate_tool_routes as routes

    started = []
    monkeypatch.setattr(routes, "_resolve_delegation_credentials", credentials)
    monkeypatch.setattr(run_agent, "AIAgent", _Child)
    monkeypatch.setattr(dt, "_run_batch", lambda batch, background: json.dumps(
        {"results": [{"task_index": i, "status": "completed", "summary": "ok"} for i, _, _ in batch.children]}))
    parent._current_turn_id = turn
    with bind_subagent_parent(parent):
        directive = h.tool("delegate_task", args, parent.session_id, turn, "call-%s" % turn)
        if directive.action == "block":
            return SimpleNamespace(blocked=directive.message, args=None, result=None, sessions=[], ids=[], index=[])
        final = {**args, **(directive.modified_args or {})}
        h.stock.add("subagent_start", lambda **kw: started.append(kw))
        try:
            result = dt.delegate_task(**final, parent_agent=parent)
        finally:
            h.manager._hooks["subagent_start"].pop()
        result = _transformed(h, parent, final, result, turn)
    return SimpleNamespace(blocked=None, args=final, result=result, sessions=[kw["child_session_id"] for kw in started],
                           ids=[kw["child_subagent_id"] for kw in started],
                           index=[int(kw["child_subagent_id"].split("-")[1]) for kw in started])


def _transformed(h, parent, args, result, turn):
    """The delegate_task result after the plugins' transform_tool_result, as the agent loop returns it: the FIRST
    string a hook returns wins (model_tools.py ``_apply_transform_tool_result_hook``)."""
    outs = h.fire("transform_tool_result", tool_name="delegate_task", args=args, result=result,
                  session_id=parent.session_id, task_id=parent.session_id, turn_id=turn,
                  tool_call_id="call-%s" % turn, duration_ms=1)
    return next((out for out in outs if isinstance(out, str)), result)
