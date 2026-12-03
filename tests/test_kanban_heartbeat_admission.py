"""Offline admission contract on the real gateway/session store and stock Kanban CAS."""

# pyright: reportMissingImports=false

import dataclasses
import importlib.util
import os
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import test_kanban_heartbeat_host as fixture


class KanbanAdmission(fixture.HeartbeatHostContract):
    def setup_admission(self):
        self.assertIsNotNone(importlib.util.find_spec("harnessrunner.kanban_gateway"),
                             "missing authenticated Kanban admission")
        from harnessrunner.kanban_gateway import DelegationScope
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        self.kb = kb
        self.workspace = self.scratch / "workspace"
        self.workspace.mkdir()
        self.board = kb.DEFAULT_BOARD
        self.conn = self.enterContext(closing(kbc.connect(board=self.board)))
        self.task = kb.create_task(self.conn, board=self.board, title="Fixture only", body="private work content",
                                   assignee="harness:manual", workspace_kind="dir",
                                   workspace_path=str(self.workspace))
        entry = self.runner.session_store.lookup_by_session_key(self.routes["42"])
        assert entry is not None
        self.owner = entry.session_id
        self.parent = SimpleNamespace(session_id=self.owner, _delegate_depth=0)
        self.scope = DelegationScope(enabled=True, profile="default", route=self.routes["42"], actor="42",
                                     board=self.board, workspace=self.workspace, assignee="harness:manual",
                                     pi_model="openai-codex/fixture-model")

    def card(self):
        card = self.kb.get_task(self.conn, self.task)
        assert card is not None
        return card

    @contextmanager
    def turn(self, **overrides):
        from agent.subagent_lifecycle import bind_subagent_parent
        from gateway.platforms.event import MessageEvent
        from gateway.session_context import clear_session_vars, set_session_vars

        event = MessageEvent(text="delegate explicitly", source=self.sources["42"], message_id="admission-fixture")
        state = self.runner._session_state(self.routes["42"]).turn
        state.agent, state.event, state.started_ts = self.parent, event, time.time()
        values = {"session_key": self.routes["42"], "session_id": self.owner, "profile": "default", "actor_id": "42",
                      "turn_event": event}
        values.update(overrides)
        tokens = set_session_vars(**values)
        try:
            with bind_subagent_parent(self.parent):
                yield event
        finally:
            clear_session_vars(tokens)
            state.clear()

    def admit(self, **overrides):
        from harnessrunner.kanban_gateway import harness_delegate_kanban

        return harness_delegate_kanban({"board": self.board, "task_id": self.task, "backend": "pi", **overrides},
                                       manager=self.manager, scope=self.scope)

    async def test_only_exact_active_authenticated_owner_claims_ready_card(self):
        self.setup_admission()
        with self.turn():
            grant = self.admit()
        card = self.card()
        self.assertEqual((card.status, card.assignee), ("running", self.scope.assignee))
        self.assertEqual(card.claim_lock, grant.claim)
        self.assertTrue(grant.claim.startswith(self.kb._host_prefix()))
        self.assertNotEqual(grant.step_id, self.task)
        self.assertEqual(grant.owner, ("default", self.routes["42"], self.owner))
        self.assertEqual([e.kind for e in self.kb.list_events(self.conn, self.task)], ["created", "claimed"])

    async def test_missing_mixed_internal_or_stale_actor_never_claims(self):
        self.setup_admission()
        for case in ("missing", "mixed", "internal", "inactive", "wrong-event", "wrong-agent"):
            with self.subTest(case=case), self.turn(actor_id="" if case == "missing" else "42") as event:
                state = self.runner._session_state(self.routes["42"]).turn
                if case == "mixed":
                    event.user_id = ""
                if case == "internal":
                    event.internal = True
                if case == "inactive":
                    state.started_ts = 0
                if case == "wrong-event":
                    state.event = object()
                if case == "wrong-agent":
                    state.agent = object()
                with self.assertRaises(ValueError):
                    self.admit()
        self.assertEqual(self.card().status, "ready")

    async def test_wrong_profile_route_session_or_delegated_context_never_claims(self):
        self.setup_admission()
        from agent.delegation_context import delegated_child_context

        for values in ({"profile": "other"}, {"session_key": self.routes["43"]}, {"session_id": "other"},
                       {"turn_event": None}, {"actor_id": "43"}):
            with self.subTest(values=values), self.turn(**values), self.assertRaises(ValueError):
                self.admit()
        with self.turn(), delegated_child_context("child"), self.assertRaises(ValueError):
            self.admit()
        self.parent._delegate_depth = 1
        with self.turn(), self.assertRaises(ValueError):
            self.admit()
        self.assertEqual(self.card().status, "ready")

    async def test_disabled_standalone_env_and_extra_parameters_have_no_authority(self):
        self.setup_admission()
        with patch.dict(os.environ, {"HERMES_SESSION_ACTOR_ID": "42", "HERMES_SESSION_KEY": self.scope.route}), \
                self.assertRaises(ValueError):
            self.admit()
        with self.turn():
            for params in ({"board": "other"}, {"backend": "codex"}, {"claim": "forged"}, {"task_id": "missing"}):
                with self.subTest(params=params), self.assertRaises(ValueError):
                    self.admit(**params)
            self.scope = dataclasses.replace(self.scope, enabled=False)
            with self.assertRaises(ValueError):
                self.admit()
        self.assertEqual(self.card().status, "ready")

    async def test_already_running_without_pid_and_lost_assignee_cas_are_refused(self):
        self.setup_admission()
        with self.turn():
            self.kb.assign_task(self.conn, self.task, "other")
            with self.assertRaises(ValueError):
                self.admit()
            self.kb.assign_task(self.conn, self.task, self.scope.assignee)
            self.admit()
            with self.assertRaises(ValueError):
                self.admit()
        self.assertIsNone(self.card().worker_pid)

    async def test_only_reserved_nonspawnable_manual_lane_is_admitted(self):
        from hermes_cli import kanban_db_dispatch as kbd

        self.setup_admission()
        with self.turn():
            original = self.scope
            for lane in ("default", "other", ""):
                self.scope = dataclasses.replace(original, assignee=lane)
                with self.subTest(lane=lane), self.assertRaises(ValueError):
                    self.admit()
            self.scope = original
            for predicate in (None, lambda _: True):
                with patch.object(kbd, "_profile_exists_fn", return_value=predicate), self.assertRaises(ValueError):
                    self.admit()
        self.assertEqual(self.card().status, "ready")

    async def test_public_tool_registration_is_default_off(self):
        import harnessrunner
        from harnessrunner.tools import TOOLS
        from tools.registry import registry

        self.assertNotIn("harness_delegate_kanban", [name for name, *_ in TOOLS])
        with patch.object(harnessrunner, "_check_clis"):
            harnessrunner.register(self.ctx)
        self.addCleanup(self.manager.unload, self.ctx.manifest)
        self.assertIsNone(registry.get_entry("harness_delegate_kanban", scope=self.manager.scope_key))


def load_tests(loader, _suite, _pattern):
    return loader.suiteClass(KanbanAdmission(name) for name in KanbanAdmission.__dict__ if name.startswith("test_"))
