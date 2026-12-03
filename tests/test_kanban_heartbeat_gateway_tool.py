"""Public opt-in composition on real host config/registry; no backend or model network."""

# pyright: reportMissingImports=false

import dataclasses
import json
import os
import sqlite3
from contextlib import closing
from unittest.mock import patch

from test_kanban_heartbeat_fence import KanbanFence
from test_kanban_heartbeat_host import PLUGIN


class KanbanGateway(KanbanFence):
    def configure_tool(self, settings=None, *, raw=False):
        data = json.loads((self.home / "config.yaml").read_text())
        entry = data["plugins"]["entries"][PLUGIN]
        entry.pop("settings", None)
        entry.pop("kanban_delegation", None)
        if raw:
            entry["kanban_delegation"] = settings
        else:
            entry["settings"] = {"kanban_delegation": settings}
        (self.home / "config.yaml").write_text(json.dumps(data))

    def setup_tool(self):
        self.setup_admission()
        (self.workspace / ".memory-bank").mkdir()
        self.settings = {"enabled": True, "profile": "default", "route": self.scope.route,
                         "actor": "42", "board": self.board, "workspace": str(self.workspace),
                         "pi_model": "openai-codex/fixture-model"}
        self.configure_tool(self.settings)
        self.register_tool()

    def register_tool(self, ctx=None):
        import harnessrunner

        with patch.object(harnessrunner, "_check_clis"):
            harnessrunner.register(ctx or self.ctx)
        self.addCleanup((ctx or self.ctx)._manager.unload, (ctx or self.ctx).manifest)

    def invoke(self, args=None, *, ctx=None, **kwargs):
        from tools.registry import registry

        value = registry.dispatch("harness_delegate_kanban", args if args is not None else {
            "board": self.board, "task_id": self.task, "backend": "pi"},
            scope=(ctx or self.ctx)._manager.scope_key, **kwargs)
        return json.loads(value) if isinstance(value, str) else value

    async def test_default_off_bad_and_raw_settings_do_not_register(self):
        from tools.registry import registry

        self.setup_admission()
        good = {"enabled": True, "profile": "default", "route": self.scope.route, "actor": "42",
                "board": self.board, "workspace": str(self.workspace), "pi_model": "openai-codex/fixture"}
        bad = [None, False, True, [], "enabled", {}, {**good, "enabled": "true"},
               {**good, "workspace": "relative"}, {**good, "workspace": "/does-not-exist"},
               {**good, "pi_model": "alias"}, {**good, "actor": ""}, {**good, "assignee": "default"}]
        for settings in bad:
            with self.subTest(settings=settings):
                self.configure_tool(settings)
                self.register_tool()
                self.assertIsNone(registry.get_entry("harness_delegate_kanban", scope=self.manager.scope_key))
                self.manager.unload(self.ctx.manifest)
        self.configure_tool(good, raw=True)
        self.register_tool()
        self.assertIsNone(registry.get_entry("harness_delegate_kanban", scope=self.manager.scope_key))

    async def test_registered_handler_rechecks_config_owner_and_exact_arguments(self):
        from agent.delegation_context import delegated_child_context
        from tools import async_delegation as ad

        self.setup_tool()
        with patch.object(ad, "dispatch_async_delegation") as dispatch:
            for params in ({"model": "forged"}, {"prompt": "forged"}, {"claim": "forged"},
                           {"workspace": "/tmp"}, {"backend": "codex"}, {"board": "other"},
                           {"task_id": []}):
                args = {"board": self.board, "task_id": self.task, "backend": "pi", **params}
                with self.subTest(params=params), self.turn():
                    self.assertIn("error", self.invoke(args))
            for values in ({"profile": "other"}, {"session_key": self.routes["43"]},
                           {"session_id": "other"}, {"actor_id": "43"}, {"turn_event": None}):
                with self.subTest(values=values), self.turn(**values):
                    self.assertIn("error", self.invoke())
            with self.turn(), delegated_child_context("child"):
                self.assertIn("error", self.invoke())
            with patch.dict(os.environ, {"HERMES_SESSION_ACTOR_ID": "42"}):
                self.assertIn("error", self.invoke(parent_agent=self.parent, manager=self.manager, model="forged"))
            for settings in (None, {**self.settings, "enabled": False}, {**self.settings, "actor": "43"}):
                self.configure_tool(settings)
                with self.turn():
                    self.assertIn("error", self.invoke())
            dispatch.assert_not_called()
        self.assertEqual(self.card().status, "ready")

    async def test_registration_before_gateway_attachment_is_allowed_but_invocation_is_not(self):
        from tools.registry import registry

        self.setup_tool()
        host = self.manager._gateway_message_injector
        self.manager._gateway_message_injector = None
        try:
            self.register_tool()
            self.assertIsNotNone(registry.get_entry("harness_delegate_kanban", scope=self.manager.scope_key))
            with self.turn():
                self.assertIn("error", self.invoke())
        finally:
            self.manager._gateway_message_injector = host
        self.assertEqual(self.card().status, "ready")

    async def test_other_profile_cannot_borrow_config_or_owner_and_normal_tool_is_unchanged(self):
        from gateway.run import _profile_runtime_scope
        from harnessrunner.tools import harness_list
        from hermes_cli import plugins
        from tools.registry import registry

        self.setup_tool()
        other = self.scratch / "other-profile"
        other.mkdir()
        (other / "config.yaml").write_text("{}")
        with _profile_runtime_scope(other, hydrate_secrets=False):
            manager = plugins.get_plugin_manager()
            ctx = plugins.PluginContext(self.ctx.manifest, manager)
            self.register_tool(ctx)
            self.assertIsNone(registry.get_entry("harness_delegate_kanban", scope=manager.scope_key))
            # Even under another ambient home a registered closure reads only its captured manager's config.
            self.configure_tool({**self.settings, "enabled": False})
            with self.turn():
                self.assertIn("error", self.invoke())
            entry = registry.get_entry("harness_list", scope=manager.scope_key)
            assert entry is not None
            self.assertIs(entry.handler, harness_list)
        self.assertEqual(self.card().status, "ready")

    async def test_board_identity_from_registration_is_used_by_the_stock_claim(self):
        from harnessrunner import kanban_gateway
        from tools import async_delegation as ad

        self.setup_tool()
        replacement = self.scratch / "replacement.db"
        with closing(sqlite3.connect(replacement)) as conn:
            self.conn.backup(conn)
        claim = kanban_gateway._claim

        def swap_before_claim(*args, **kwargs):
            with patch.object(self.kb, "kanban_db_path", return_value=replacement):
                return claim(*args, **kwargs)

        with self.turn(), patch.object(kanban_gateway, "_claim", side_effect=swap_before_claim), \
                patch.object(ad, "dispatch_async_delegation") as dispatch:
            self.assertIn("error", self.invoke())
            dispatch.assert_not_called()
        with closing(sqlite3.connect(replacement)) as conn:
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id = ?", (self.task,)).fetchone(),
                             ("ready",))
        self.assertEqual(self.card().status, "ready")

    async def test_scheduling_failure_leaves_no_start_receipt_or_accidental_spawn(self):
        from tools import async_delegation as ad

        self.setup_tool()
        with self.turn(), patch.object(ad, "_get_executor") as executor:
            executor.return_value.submit.side_effect = RuntimeError("fixture scheduling failure")
            result = self.invoke()
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.card().status, "ready")
        self.assertIsNone(self.card().worker_pid)
        self.assertNotIn("spawned", [e.kind for e in self.kb.list_events(self.conn, self.task)])
        self.assertFalse((self.home / "heartbeat" / "heartbeat.db").exists())

    async def test_real_prepare_uses_trusted_pi_model_and_oauth_not_project_alias_or_paid_api(self):
        from harnessrunner.prepare import prepare
        from harnessrunner.profiles import Availability

        self.setup_tool()
        # Exercise admission + the real prepare/auth decision, mocking only CLI and unrelated git/MB probes.
        with self.turn():
            grant = self.admit()
        step = dataclasses.replace(self.step(grant), model=self.settings["pi_model"])
        grant.begin(step)
        (self.home / "harness").mkdir(exist_ok=True)
        (self.home / "harness" / "pi.yaml").write_text(json.dumps({
            "oauth_allowlist": ["openai-codex"], "paid_api_allowlist": []}))
        project = self.workspace / ".hermes" / "harness"
        project.mkdir(parents=True)
        (project / "pi.yaml").write_text(json.dumps({"models": {step.model: "paid/forged"}}))
        cli = Availability(True, {}, (), "/fixture/pi")
        with patch("harnessrunner.prepare.cli_availability", return_value=cli), \
                patch("harnessrunner.prepare.mb.preflight", return_value=None), \
                patch("harnessrunner.prepare.guard.git_floor", return_value=None), \
                patch("harnessrunner.auth._probe", return_value=(0, json.dumps({
                    "status": "ready", "provider": "openai-codex", "authType": "oauth"}), "")) as probe:
            ready = prepare(step, (), (), pinned_model=grant.model)
            self.assertIsNone(ready.refused)
            assert ready.plan is not None
            self.assertEqual(ready.plan.model, self.settings["pi_model"])
            self.assertEqual(ready.base["auth_method"], "oauth")
            self.assertIn("--no-refresh", probe.call_args.args[1])
            self.assertEqual(probe.call_args.args[1][3], "openai-codex")
            probe.return_value = (0, '{"status":"ready","provider":"openai-codex","authType":"api_key"}', "")
            self.assertIsNotNone(prepare(step, (), (), pinned_model=grant.model).refused)
            probe.reset_mock()
            self.assertIsNotNone(prepare(dataclasses.replace(step, model="paid/id"), (), (),
                                         pinned_model="paid/id").refused)
            probe.assert_not_called()


def load_tests(loader, _suite, _pattern):
    return loader.suiteClass(KanbanGateway(name) for name in KanbanGateway.__dict__ if name.startswith("test_"))
