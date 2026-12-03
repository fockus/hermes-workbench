"""Exercise the Workbench heartbeat consumer against the stock gateway without a model."""

# The proof runner supplies the host and unpackaged plugins on PYTHONPATH.
# pyright: reportMissingImports=false

import json
import os
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import patch

import test_kanban_heartbeat_host as fixture


class StageTwoDispatch(fixture.HeartbeatHostContract):
    def create_stall(self):
        import heartbeat
        from harnessrunner.ownership import process_start
        from harnessrunner.store import SessionStore
        from heartbeat import escalation, tick
        from heartbeat.store import Store

        heartbeat.register(self.ctx)
        path = tick.state_dir() / "heartbeat.db"
        store = Store(path)
        owner = self.runner.session_store.lookup_by_session_key(self.routes["42"])
        assert owner is not None
        binding = escalation.Binding("attempt-fixture", "claude-code", "step-fixture", "backend-fixture", "default",
                                     self.routes["42"], owner.session_id)
        now = time.time()
        pid = os.getpid()
        SessionStore().save(binding.worker, heartbeat_attempt=binding.attempt, state="running",
                            session_id=binding.worker_session, harness=binding.backend,
                            pgid=pid, started=process_start(pid))
        escalation.started(store, binding, now - 31 * 60)
        escalation.advance(tick.Tick(self.ctx, store, now))
        return store

    async def dispatch(self):
        from gateway.kanban_watchers_common import _to_thread_process_service
        from gateway.kanban_watchers_dispatcher import (
            _KanbanDispatcher,
            _resolve_dispatcher_settings,
        )
        from hermes_cli import kanban_db as kb

        dispatcher = _KanbanDispatcher(kb, _resolve_dispatcher_settings({}, kb))
        await _to_thread_process_service(dispatcher.tick_once_for_board, kb.DEFAULT_BOARD)

    async def test_real_gateway_wakes_only_bound_session_after_busy_turn(self):
        from heartbeat import escalation

        store = self.create_stall()
        await self.start_held_turn("hold active turn")
        await self.dispatch()
        await fixture.until(lambda: bool(self.automation_rows("42")))
        self.assertEqual(self.automation_rows("43"), [])
        self.assertEqual(self.turns, [("42", "hold active turn", False, None)])
        self.assertEqual(escalation.active(store)[0].phase, "scheduled")
        self.release.set()
        await self.join("42")
        self.assertEqual(len(self.turns), 2)
        chat, message, internal, command = self.turns[1]
        self.assertEqual((chat, internal, command), ("42", True, None))
        self.assertTrue(message.startswith("[kanban heartbeat] worker status unconfirmed for step-fixture"))
        await self.dispatch()
        self.assertEqual(len(self.automation_rows("42")), 1)

    async def test_production_consumer_defers_existing_approval_without_admission(self):
        from heartbeat import escalation
        from tools.approval import (
            get_pending_gateway_approval,
            resolve_gateway_approval,
        )

        store = self.create_stall()
        await self.start_held_turn("hold for human approval")
        route = self.routes["42"]
        prompt = get_pending_gateway_approval(route)
        self.assertIsNotNone(prompt)
        await self.dispatch()
        self.assertEqual(escalation.active(store)[0].phase, "wake_pending")
        self.assertEqual(get_pending_gateway_approval(route), prompt)
        self.assertEqual(self.automation_rows("42"), [])
        self.assertEqual(resolve_gateway_approval(route, "deny"), 1)
        await self.join("42")
        self.assert_approval_denied()
        await self.dispatch()
        await fixture.until(lambda: len(self.turns) == 2)
        await self.join("42")
        self.assertEqual(self.automation_rows("43"), [])
        self.assertEqual(len(self.automation_rows("42")), 1)

    def hook_event(self):
        import heartbeat
        from gateway.session_context import clear_session_vars, set_session_vars

        heartbeat.register(self.ctx)
        route = self.routes["42"]
        owner = self.runner.session_store.lookup_by_session_key(route)
        assert owner is not None
        event = SimpleNamespace(internal=True, text=fixture.WAKE,
                                message_id=json.dumps(["plugin", self.ctx.plugin_id, route, "fixture"]))
        tokens = set_session_vars(session_key=route, session_id=owner.session_id, profile="default", turn_event=event)
        self.addCleanup(clear_session_vars, tokens)
        return owner.session_id, event.text

    def collect_blocks(self, agent, text):
        from agent.turn_context import _collect_pre_llm_call_context

        blocks: list[str] = []
        _collect_pre_llm_call_context(agent, effective_task_id="fixture", turn_id="turn", original_user_message=text,
                                      messages=[], conversation_history=[], blocks=blocks)
        return blocks

    async def test_real_hook_blocks_wake_when_owner_lookup_fails(self):
        from agent.subagent_lifecycle import bind_subagent_parent

        owner, text = self.hook_event()
        agent = SimpleNamespace(session_id=owner, model="fixture")
        with bind_subagent_parent(agent), patch.object(self.runner.session_store, "lookup_by_session_key",
                                                       side_effect=sqlite3.OperationalError("fixture fault")):
            self.assertEqual(self.collect_blocks(agent, text), ["Heartbeat status request is no longer current."])

    async def test_real_hook_ignores_parent_wake_in_nested_child_turn(self):
        from agent.delegation_context import delegated_child_context
        from agent.subagent_lifecycle import bind_subagent_parent

        self.hook_event()
        child = SimpleNamespace(session_id="grandchild", model="fixture", _subagent_id="worker",
                                _parent_session_id="child", _delegate_depth=2)
        with delegated_child_context(child.session_id), bind_subagent_parent(child):
            self.assertEqual(self.collect_blocks(child, "child's actual task"), [])


def load_tests(loader, _suite, _pattern):
    return loader.suiteClass(StageTwoDispatch(name) for name in StageTwoDispatch.__dict__ if name.startswith("test_"))
