"""Astra review round 1, part 3 (track A), NFR-002 measured for real: an idle named agent gets a message within
5 s. The spawn and the wake both run through real stock delegate_task (background dispatch, stock continue,
the child's saved transcript); only inference is stubbed in process (the stock tests' scripted-model pattern,
tests/tools/test_delegate_continue.py). The plugin's own share of the send is timed apart from the delivery."""

import json
import threading
import time
from unittest.mock import MagicMock

GOAL = "Collect the failing test names of the last CI run"
DELIVERY_S, PLUGIN_OVERHEAD_S = 5.0, 0.5


class ScriptedModel:
    """Stands in for AIAgent's inference: each turn lands in the child's SessionDB like a real transcript, and
    the moment a turn sees ``watch`` is recorded."""

    def __init__(self, watch):
        self.watch, self.seen, self.at = watch, threading.Event(), None

    def __call__(self, **kw):
        child = MagicMock()
        child.session_id = kw.get("session_id") or "child-%s" % time.monotonic_ns()
        child.model, child.provider = kw.get("model"), kw.get("provider")
        child._parent_session_id = kw.get("parent_session_id")
        child.get_activity_summary.return_value = {"api_call_count": 1, "current_tool": None, "last_activity_ts": 0}
        db = kw["session_db"]

        def run_conversation(user_message, conversation_history=None, **_):
            if self.watch in str(user_message) and not self.seen.is_set():
                self.at = time.monotonic()
                self.seen.set()
            db.create_session(child.session_id, "subagent", parent_session_id=kw.get("parent_session_id"))
            db.append_message(child.session_id, "user", user_message)
            db.append_message(child.session_id, "assistant", "done")
            return {"final_response": "done", "completed": True, "api_calls": 1}

        child.run_conversation.side_effect = run_conversation
        return child


def _parent(store):
    from hermes_state import SessionDB

    parent = MagicMock()
    parent.base_url, parent.api_key, parent.provider = "https://openrouter.ai/api/v1", "parent-key", "openrouter"
    parent.api_mode, parent.model, parent.platform = "chat_completions", "parent-model", "cli"
    parent.providers_allowed = parent.providers_ignored = parent.providers_order = parent.provider_sort = None
    parent.session_id, parent._delegate_depth, parent._interrupt_requested = "main", 0, False
    parent._current_turn_id = "t1"
    parent.enabled_toolsets, parent.disabled_toolsets = ["terminal", "file", "web"], []
    parent._session_db = SessionDB(db_path=store)  # outside HERMES_HOME: stock's live-system guard
    parent._session_db.create_session("main", "cli")
    parent._active_children, parent._active_children_lock = [], threading.Lock()
    parent._print_fn = parent.tool_progress_callback = parent.thinking_callback = None
    return parent


def _finished(delegation_id):
    from tools.process_registry import process_registry

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        while not process_registry.completion_queue.empty():
            event = process_registry.completion_queue.get_nowait()
            if event.get("type") == "async_delegation" and event.get("delegation_id") == delegation_id:
                return event
        time.sleep(0.01)
    raise AssertionError("the spawn of %s never completed" % delegation_id)


def test_an_idle_named_agent_receives_a_message_within_5s_through_stock_continue(boot, monkeypatch, store):
    import run_agent
    import tools.delegate_tool as dt
    from agent.subagent_lifecycle import bind_subagent_parent

    model = ScriptedModel("wake up and rerun the suite")
    monkeypatch.setattr(run_agent, "AIAgent", model)
    h, parent = boot(), _parent(store)
    args = {"tasks": [{"goal": GOAL, "name": "timer"}], "background": True}
    with bind_subagent_parent(parent):
        directive = h.tool("delegate_task", args, "main")
        out = json.loads(dt.delegate_task(**{**args, **(directive.modified_args or {})}, parent_agent=parent))
        h.fire("transform_tool_result", tool_name="delegate_task", args=args, result=json.dumps(out),
               session_id="main", task_id="main", turn_id="t1", tool_call_id="call-1", duration_ms=1)
    assert out["status"] == "dispatched", out
    _finished(out["delegation_id"])

    stock, handles, real = [], [], dt.delegate_task

    def timed(**kw):
        began = time.monotonic()
        try:
            handles.append(real(**kw))
            return handles[-1]
        finally:
            stock.append(time.monotonic() - began)

    monkeypatch.setattr(dt, "delegate_task", timed)
    sent_at = time.monotonic()
    sent = json.loads(h.plugin_tools()["send_message"].handler({"to": "timer", "text": model.watch},
                                                                session_id="main"))
    returned_at = time.monotonic()

    assert sent.get("via") == "continue", sent
    assert model.seen.wait(DELIVERY_S), "the idle agent never received the message"
    assert model.at - sent_at < DELIVERY_S  # the delivery guarantee: the recipient's own turn saw it
    assert (returned_at - sent_at) - sum(stock) < PLUGIN_OVERHEAD_S  # the plugin's share of the send
    _finished(json.loads(handles[0])["delegation_id"])  # nothing of this test is left in the process queue
