"""keep-going: continue the turn while the agent's todo list has open items and keeps moving."""
import importlib.util
import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "keep-going" / "__init__.py"


class Host:
    """The slice of Hermes's PluginContext the plugin uses."""

    def __init__(self, inject_ok=True):
        self.hooks, self.injected, self.inject_ok = {}, [], inject_ok

    def register_hook(self, name, callback, **kwargs):
        self.hooks[name] = callback

    def inject_message(self, content, role="user", **kwargs):
        self.injected.append(content)
        return self.inject_ok


@pytest.fixture
def host():
    spec = importlib.util.spec_from_file_location("keep_going_plugin", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    h = Host()
    module.register(h)
    return h


def todo(host, items, revision, session="s1", name="todo_list"):
    result = json.dumps({"todos": [{"id": str(i), "content": c, "status": s} for i, (c, s) in enumerate(items)],
                         "revision": revision})
    host.hooks["post_tool_call"](tool_name=name, args={}, result=result, session_id=session)


def user_turn(host, text="do the task", session="s1", parent=""):
    host.hooks["pre_llm_call"](session_id=session, user_message=text, parent_session_id=parent)


def verify(host, response="Done with step one.", session="s1"):
    return host.hooks["pre_verify"](session_id=session, attempt=0, final_response=response, changed_paths=["a.py"])


def test_open_todos_continue_turn_and_list_items(host):
    user_turn(host)
    todo(host, [("write tests", "completed"), ("implement", "in_progress"), ("docs", "pending")], 1)

    verdict = verify(host)

    assert verdict["action"] == "continue"
    assert "implement" in verdict["message"] and "docs" in verdict["message"]
    assert "write tests" not in verdict["message"]


def test_all_done_or_no_todos_lets_turn_finish(host):
    user_turn(host)
    assert verify(host) is None
    todo(host, [("a", "completed"), ("b", "cancelled")], 2)
    assert verify(host) is None


def test_question_or_blocked_answer_stops(host):
    user_turn(host)
    todo(host, [("deploy", "pending")], 1)
    assert verify(host, "Which environment should I deploy to?") is None
    assert verify(host, "I am blocked: the API key is missing.") is None


def test_stops_after_three_continuations_without_progress(host):
    user_turn(host)
    todo(host, [("x", "pending")], 1)
    results = [verify(host) for _ in range(6)]
    # first continuation counts as progress, then three more without a todo revision change
    assert [r is not None for r in results] == [True, True, True, True, False, False]
    todo(host, [("x", "in_progress")], 2)
    assert verify(host) is not None


def test_per_message_cap_resets_on_new_user_message(host):
    user_turn(host)
    for revision in range(1, 13):
        todo(host, [("x", "pending")], revision)
        last = verify(host)
    assert last is None  # 10 continuations per user message at most
    user_turn(host, "keep going please")
    todo(host, [("x", "pending")], 99)
    assert verify(host) is not None


def test_turn_end_with_open_todos_injects_continuation(host):
    user_turn(host)
    todo(host, [("refactor", "pending")], 1)

    host.hooks["post_llm_call"](session_id="s1", user_message="do the task", assistant_response="Started.")

    assert len(host.injected) == 1 and host.injected[0].startswith("[keep-going]")
    # the injected message is not a new user message: the per-message cap keeps counting
    user_turn(host, host.injected[0])
    host.hooks["post_llm_call"](session_id="s1", user_message=host.injected[0], assistant_response="More.")
    assert len(host.injected) == 2


def test_subagent_sessions_are_ignored(host):
    user_turn(host, session="child", parent="s1")
    todo(host, [("x", "pending")], 1, session="child")
    assert verify(host, session="child") is None
    host.hooks["post_llm_call"](session_id="child", user_message="t", assistant_response="ok")
    assert host.injected == []


def test_legacy_todo_alias_and_garbage_results_are_handled(host):
    user_turn(host)
    todo(host, [("x", "pending")], 1, name="todo")
    assert verify(host) is not None
    host.hooks["post_tool_call"](tool_name="todo_list", args={}, result="not json", session_id="s1")
    host.hooks["post_tool_call"](tool_name="terminal", args={}, result="{}", session_id="s1")
    assert verify(host) is not None
