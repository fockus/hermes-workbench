"""Regression contracts for board authority, model receipt, and cross-process writes."""

import ast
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
