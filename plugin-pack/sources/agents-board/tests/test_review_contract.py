"""Regression contracts for board authority, model receipt, and cross-process writes."""

import ast
import copy
import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Optional
from unittest import mock

try:
    from . import support
except ImportError:
    import support

plugin = support.load()
registry = plugin.registry


def core_function(path, name, **bindings):
    """Run the actual core hook seams without bootstrapping a provider or the Hermes CLI."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    target = next(item for item in tree.body if getattr(item, "name", None) == name)
    namespace = {"Any": Any, "Optional": Optional, **bindings}
    exec(compile(ast.Module(body=[target], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]


def core_functions(path, names, **bindings):
    """Exec several real top-level definitions from one core file into a shared namespace."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets = [item for item in tree.body if getattr(item, "name", None) in names]
    namespace = {"Any": Any, "Optional": Optional, **bindings}
    exec(compile(ast.Module(body=targets, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


@dataclass
class _MiddlewareResult:
    """The core's RequestMiddlewareResult shape (hermes_cli/middleware.py:29)."""

    payload: Any
    original_payload: Any
    changed: bool = False
    trace: list = field(default_factory=list)


class ReviewContract(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.board = registry.Board(registry.default_root(self.home))
        self.ctx = support.FakeCtx()
        self.hooks = plugin.Hooks(self.ctx, self.board)

    def test_inbox_defaults_to_caller_and_denial_does_not_consume(self):
        self.hooks.inbox.append("mine", "peer", "my note")
        self.hooks.inbox.append("peer", "mine", "their note")
        denied = json.loads(self.hooks.msg({"read_from": "peer"}, session_id="mine"))
        self.assertIn("error", denied)
        self.assertTrue(self.hooks.inbox.has_new("peer"))
        self.assertEqual(json.loads(self.hooks.msg({}, session_id="mine"))["messages"][0]["text"],
                         "my note")
        self.assertIn("error", json.loads(self.hooks.msg({"read_from": "peer"})))

    def test_peek_rejects_different_session_before_dereferencing_sources(self):
        with mock.patch.object(self.hooks.peeker, "tail", return_value={"error": "peek_forbidden"}) as tail:
            json.loads(self.hooks.peek({"agent_id": "peer"}, session_id="mine"))
        self.assertEqual(tail.call_args.kwargs.get("caller_session_id"), "mine")
        with mock.patch.object(self.hooks.peeker, "tail") as tail:
            self.assertIn("error", json.loads(self.hooks.peek({"agent_id": "peer"})))
        tail.assert_not_called()

    def test_cross_inbox_requires_explicit_boolean_opt_in(self):
        self.hooks.inbox.append("peer", "mine", "shared note")
        for value in ("true", True):
            with self.subTest(value=value):
                context = support.FakeCtx({"tools": {"allow_cross_inbox": value}})
                hooks = plugin.Hooks(context, self.board)
                result = json.loads(hooks.msg({"read_from": "peer"}, session_id="mine"))
                self.assertEqual("messages" in result, value is True)

    def test_auto_registered_tools_do_not_run_on_telegram(self):
        self.ctx.session_surface = lambda: "telegram"
        for handler in (self.hooks.tool, self.hooks.msg, self.hooks.peek):
            with self.subTest(handler=handler):
                self.assertEqual(json.loads(handler({}, session_id="mine"))["error"], "platform_not_enabled")

    def test_cross_profile_delegate_returns_json_error_without_spooling(self):
        self.hooks.subagent_start(**support.start_payload())
        child = SimpleNamespace(_subagent_id="sub-1", session_id="sess-child",
                                _delegate_profile_home=self.home / "profiles" / "other")
        native = ModuleType("tools.delegate_tool_registry")
        native._active_subagents_lock = threading.Lock()
        native._active_subagents = {"sub-1": {"agent": child}}
        with mock.patch.dict(sys.modules, {"tools.delegate_tool_registry": native}):
            result = json.loads(self.hooks.msg({"to": "sub-1", "text": "a status note"},
                                               session_id="sess-parent"))
            self.assertEqual(result["error"], "cross_profile_recipient")
            self.assertFalse(self.hooks.inbox.path("sess-child").exists())
            child._delegate_profile_home = self.home
            result = json.loads(self.hooks.msg({"to": "sub-1", "text": "a status note"},
                                               session_id="sess-parent"))
            self.assertTrue(result["ok"])

    def test_request_matching_is_scoped_to_turn_and_includes_exact_inbox_frame(self):
        self.hooks.inbox.append("mine", "peer", "delivery")
        block = self.hooks.pre_llm_call(session_id="mine", turn_id="stable")["context"]
        self.hooks.pre_api_request(turn_id="stable", api_request_id="old",
                                   request_messages=[{"role": "user", "content": block},
                                                     {"role": "user", "content": "current turn"}])
        self.hooks.post_api_request(turn_id="stable", api_request_id="old")
        self.assertTrue(self.hooks.inbox.has_new("mine"))
        self.hooks.pre_api_request(turn_id="stable", api_request_id="sent",
                                   request_messages=[{"role": "user", "content": [
                                       {"type": "input_text", "text": "prompt\\n" + block}]}])
        self.hooks.post_api_request(turn_id="other", api_request_id="sent")
        self.assertTrue(self.hooks.inbox.has_new("mine"))
        self.hooks.post_api_request(turn_id="stable", api_request_id="sent", session_id="rotated")
        self.assertTrue(self.hooks.inbox.has_new("mine"))  # answered, but the turn has not finalized
        self.hooks.post_llm_call(turn_id="stable")
        self.assertFalse(self.hooks.inbox.has_new("mine"))
        self.assertFalse(self.hooks.inbox.pos_path("rotated").exists())

    @unittest.skipUnless(os.environ.get("AGENTS_BOARD_HERMES_CORE"), "Hermes checkout not supplied")
    def test_core_preflight_local_error_finalizes_without_consuming_inbox(self):
        root = Path(os.environ["AGENTS_BOARD_HERMES_CORE"])
        preflight = core_function(
            root / "agent/turn_preflight_gate.py", "run_preflight_gate",
            PreflightGateVerdict=SimpleNamespace, suppress=suppress,
            append_message=lambda messages, row: messages.append(row))
        dispatch = mock.Mock(side_effect=lambda hook, _logger, **payload:
                                  self.hooks.post_llm_call(**payload) if hook == "post_llm_call" else None)
        finalizer = core_function(
            root / "agent/turn_finalizer.py", "_apply_output_hooks",
            apply_llm_output_transform=lambda _agent, response, **_: (response, False, None),
            build_review_signals=lambda *_, **__: {}, _invoke_hook_safely=dispatch)
        agent = SimpleNamespace(session_id="mine", model="test", _emit_diagnostic_status=mock.Mock(),
                                iteration_budget=SimpleNamespace(refund=mock.Mock()))
        self.hooks.inbox.append("mine", "peer", "still unread")
        block = self.hooks.pre_llm_call(session_id=agent.session_id, turn_id="preflight-fail")["context"]
        messages = [{"role": "user", "content": block}]
        loop = ModuleType("agent.conversation_loop")
        loop._ollama_context_limit_error = lambda *_: "Local runtime context too small"
        lifecycle = ModuleType("hermes_cli.lifecycle")
        lifecycle.has_hook = lambda _: True
        lease = ModuleType("agent.side_question_lease")
        lease.issue_side_question_token = lambda *_: None
        with mock.patch.dict(sys.modules, {"agent.conversation_loop": loop,
                                           "hermes_cli.lifecycle": lifecycle,
                                           "agent.side_question_lease": lease}):
            gated = preflight(agent, messages=messages, request_pressure_tokens=8000,
                              _moa_prepared_request=None, pending_moa_prepared_request=None,
                              system_message="", user_message="hi", active_system_prompt="",
                              conversation_history=[], api_call_count=1, compression_attempts=0,
                              max_compression_attempts=3, effective_task_id="task", final_response=None,
                              failed=False, _turn_exit_reason="", _compression_timeout_exhausted=False,
                              _preflight_compression_blocked=False, _provider_overflow_recovery_pending=False,
                              _last_preflight_pressure=None)
            self.assertEqual((gated.action, gated.api_call_count, gated.failed), ("break", 0, True))
            finalizer(agent, gated.final_response, logging.getLogger(__name__), platform="tui",
                      effective_task_id="task", turn_id="preflight-fail", original_user_message="hi",
                      messages=messages)
        dispatch.assert_called_once()
        self.assertTrue(self.hooks.inbox.has_new(agent.session_id))
        resent = self.hooks.pre_llm_call(session_id=agent.session_id, turn_id="retry")["context"]
        self.assertIn("still unread", resent)

    @unittest.skipUnless(os.environ.get("AGENTS_BOARD_HERMES_CORE"), "Hermes checkout not supplied")
    def test_core_llm_request_middleware_delivers_an_extension_on_a_later_model_call(self):
        """The real hermes_cli.middleware chain applies the plugin's {"request": ...} replacement.

        agent/turn_api_request.py:165-171 fires this middleware once per provider request with
        task_id/turn_id/api_request_id/session_id; the replacement request then feeds
        pre_api_request, so the existing per-chunk receipt still confirms it.
        """
        root = Path(os.environ["AGENTS_BOARD_HERMES_CORE"])
        self.hooks.inbox.append("mine", "peer", "first")
        first = self.hooks.pre_llm_call(session_id="mine", turn_id="turn-1")["context"]
        self.hooks.pre_api_request(turn_id="turn-1", api_request_id="api-1",
                                   request_messages=[{"role": "user", "content": first}])
        self.hooks.post_api_request(turn_id="turn-1", api_request_id="api-1")
        self.hooks.inbox.append("mine", "peer", "second")

        calls = []

        def invoke_middleware(kind, _payload_key=None, **kwargs):
            calls.append((kind, _payload_key, kwargs.get("turn_id"), kwargs.get("session_id")))
            result = self.hooks.llm_request(
                request=kwargs["request"], turn_id=kwargs.get("turn_id"),
                session_id=kwargs.get("session_id"))
            return [result] if result else []

        manager = ModuleType("hermes_cli.plugins")
        manager.invoke_middleware = invoke_middleware
        manager.has_middleware = lambda kind: kind == "llm_request"
        package = ModuleType("hermes_cli")
        package.__path__ = []
        values = core_functions(
            root / "hermes_cli/middleware.py",
            ("_safe_copy", "middleware_payload", "_apply_request_chain", "apply_llm_request_middleware"),
            RequestMiddlewareResult=_MiddlewareResult, deepcopy=copy.deepcopy,
            logger=logging.getLogger(__name__),
            OBSERVER_SCHEMA_VERSION="hermes.observer.v1",
            MIDDLEWARE_SCHEMA_VERSION="hermes.middleware.v1",
            LLM_REQUEST_MIDDLEWARE="llm_request")
        with mock.patch.dict(sys.modules, {"hermes_cli": package, "hermes_cli.plugins": manager}):
            applied = values["apply_llm_request_middleware"](
                {"model": "m", "messages": [{"role": "user", "content": first}]},
                task_id="task", turn_id="turn-1", api_request_id="api-2", session_id="mine",
                platform="cli", model="m", provider="p", base_url="", api_mode="chat_completions",
                api_call_count=2)
        self.assertTrue(applied.changed)
        self.assertEqual(applied.trace[0]["source"], "agents-board")
        self.assertEqual(applied.trace[0]["reason"], "mid-turn inbox delivery")
        self.assertEqual(calls, [("llm_request", "request", "turn-1", "mine")])
        block = applied.payload["messages"][-1]["content"]
        self.assertIn('"second"', block)
        self.assertNotIn('"first"', block)
        # The effective request is what pre_api_request receives; the receipt commits at turn end.
        self.hooks.pre_api_request(turn_id="turn-1", api_request_id="api-2",
                                   request_messages=applied.payload["messages"])
        self.hooks.post_api_request(turn_id="turn-1", api_request_id="api-2")
        self.hooks.post_llm_call(turn_id="turn-1")
        self.assertFalse(self.hooks.inbox.has_new("mine"))

    @unittest.skipUnless(os.environ.get("AGENTS_BOARD_HERMES_CORE"), "Hermes checkout not supplied")
    def test_core_codex_preflight_leaves_the_typed_midturn_item_unchanged(self):
        """The appended typed item is already the core's own wire shape.

        The ChatGPT Codex backend rejects a role message with string content (#51512) and the core
        preflights every input item to typed parts before the middleware runs
        (codex_responses_adapter.py:712-716,959-989). The middleware appends AFTER that preflight, so
        its item must come back from the core's own preflight byte-for-byte unchanged.
        """
        root = Path(os.environ["AGENTS_BOARD_HERMES_CORE"])
        self.hooks.inbox.append("mine", "peer", "first")
        first = self.hooks.pre_llm_call(session_id="mine", turn_id="turn-1")["context"]
        self.hooks.pre_api_request(turn_id="turn-1", api_request_id="api-1",
                                   request_messages=[{"role": "user", "content": first}])
        self.hooks.post_api_request(turn_id="turn-1", api_request_id="api-1")
        self.hooks.inbox.append("mine", "peer", "second")
        typed = {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "hi"}]}
        result = self.hooks.llm_request(request={"model": "codex", "input": [typed]},
                                        session_id="mine", turn_id="turn-1")
        item = result["request"]["input"][-1]
        sys.path.insert(0, str(root))
        try:
            from agent.codex_responses_adapter import _preflight_codex_input_items
        finally:
            sys.path.remove(str(root))
        self.assertEqual(_preflight_codex_input_items([item]), [item])

    def test_rotated_stop_uses_native_child_identity_in_state(self):
        self.hooks.subagent_start(**support.start_payload())
        with sqlite3.connect(self.home / "state.db") as db:
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, model_config TEXT)")
            db.execute("INSERT INTO sessions VALUES (?, ?)", ("rotated", json.dumps({
                "_subagent_id": "sub-1", "_delegate_from": "sess-parent",
            })))
        self.hooks.subagent_stop(**support.stop_payload(child_session_id="rotated"))
        board = self.board.read()["agents"]
        self.assertEqual(board["sub-1"]["status"], "completed")
        self.assertNotIn("rotated", board)
        self.assertEqual(board["sub-1"]["session_id"], "rotated")

    def test_external_task_update_cannot_reopen_after_concurrent_finish(self):
        external = registry.Board(self.board.root)
        entered, can_lock = threading.Event(), threading.Event()
        errors = []
        self.board.start_session("worker", task="original")
        lock = external._lock

        @contextmanager
        def delayed():
            entered.set()
            if not can_lock.wait(5):
                raise TimeoutError("test lock wait")
            with lock():
                yield

        def update():
            try:
                external.external_session("worker", action="update", task="later task")
            except Exception as error:
                errors.append(error)

        with mock.patch.object(external, "_lock", delayed):
            writer = threading.Thread(target=update)
            writer.start()
            ready = entered.wait(1)
            try:
                self.board.finish_session("worker", summary="finished")
            finally:
                can_lock.set()
                writer.join(5)
        self.assertTrue(ready)
        self.assertFalse(writer.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIn("already completed", str(errors[0]))
        entry = self.board.read()["agents"]["worker"]
        self.assertEqual((entry["status"], entry["task"], entry["summary"]),
                         ("completed", "original", "finished"))

    def test_external_sweep_is_claimed_by_exactly_one_hermes_observer(self):
        external = registry.Board(self.board.root)
        external.start_session("slow-worker")
        future = datetime.now(timezone.utc) + timedelta(seconds=registry.STALE_AFTER_S + 1)
        self.assertEqual(len(external.sweep(future)), 1)
        journal = self.board.root / "events.jsonl"
        events = [json.loads(line) for line in journal.read_text().splitlines() if line]
        self.assertEqual(len(events), 1)
        observer = mock.Mock()
        barrier = threading.Barrier(2)
        boards = [registry.Board(self.board.root), registry.Board(self.board.root)]

        def write(board, sid):
            barrier.wait(timeout=5)
            board.start_session(sid)

        for board in boards:
            board.on_stale = observer
        with ThreadPoolExecutor(2) as pool:
            writes = [pool.submit(write, board, "helper-%d" % index) for index, board in enumerate(boards)]
            for job in writes:
                job.result(timeout=5)
        observer.assert_called_once()
        self.assertEqual(observer.call_args.args[0][0]["agent_id"], "slow-worker")
        self.assertEqual(len(journal.read_text().splitlines()), 1)
