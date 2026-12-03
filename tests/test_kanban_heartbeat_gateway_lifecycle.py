"""Registered handler -> stock background executor -> real prepare/Runner/receipt/completion."""

# pyright: reportMissingImports=false

import asyncio
import json
import os
import sys
import time
from unittest.mock import patch

from test_kanban_heartbeat_fence import BACKEND
from test_kanban_heartbeat_gateway_tool import KanbanGateway
from test_kanban_heartbeat_host import until


class KanbanGatewayLifecycle(KanbanGateway):
    def backend(self):
        import heartbeat
        from hermes_cli import plugins

        self.setup_tool()
        # The real integration discovers the trusted heartbeat module, not a patched tracker/prepare.
        self.manager._plugins["heartbeat"] = plugins.LoadedPlugin(
            plugins.PluginManifest(name="heartbeat", key="heartbeat", source="user"),
            module=heartbeat, enabled=True)
        source = self.home.parent / ".claude" / "skills" / "memory-bank"
        source.mkdir(parents=True)
        alias = self.home.parent / ".pi" / "agent" / "skills" / "memory-bank"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(source, target_is_directory=True)
        from heartbeat.delivery import _store

        self.receipts = _store().path
        binary = self.scratch / "fixture-bin"
        binary.mkdir()
        self.enterContext(patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.defpath}))
        header = f'''#!{sys.executable}
import json, os, select, sys
if "--help" in sys.argv:
    print("-p --mode --provider --model --session-id --session --tools --extension --append-system-prompt "
          "--thinking --input-format --output-format --verbose --include-partial-messages --resume "
          "--permission-mode --settings")
    sys.exit(0)
if sys.argv[1:3] == ["auth", "check"]:
    print(json.dumps({{"status":"ready", "provider":"openai-codex", "authType":"oauth"}}))
    sys.exit(0)
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({{"loggedIn":True, "authMethod":"claude.ai"}}))
    sys.exit(0)
os.environ["FIXTURE_ROOT"] = {str(self.scratch)!r}
os.environ["FIXTURE_RECEIPTS"] = {str(self.receipts)!r}
'''
        body = BACKEND.format(python=sys.executable).split("\n", 1)[1]
        body = body.replace('time.sleep(float(os.environ.get("FIXTURE_DELAY", "0.1")))', '''\
while not (root / "release").exists():
    if "--mode" not in sys.argv:
        time.sleep(0.01)
        continue
    if not select.select([sys.stdin], [], [], 0.01)[0]:
        continue
    raw = sys.stdin.readline()
    if not raw:
        break
    command = json.loads(raw)
    with (root / "commands").open("a") as f:
        f.write(command["type"] + "\\n")
    sid = sys.argv[sys.argv.index("--session-id") + 1]
    print(json.dumps({"type":"response", "id":command["id"], "command":command["type"],
                      "success":True, "data":{"sessionId":sid}}), flush=True)
''')
        profiles = self.home / "harness"
        profiles.mkdir(exist_ok=True)
        for name in ("pi", "claude-code"):
            path = binary / ("fixture-" + name)
            path.write_text(header + body)
            path.chmod(0o700)
            (profiles / (name + ".yaml")).write_text(json.dumps({
                "binary": path.name, "oauth_allowlist": ["openai-codex"] if name == "pi" else [],
                "paid_api_allowlist": [], "fallback_chain": []}))
    async def release_backend(self):
        from tools import async_delegation as ad

        (self.scratch / "release").touch()
        await until(lambda: not ad.has_live_for_session(parent_session_id=self.owner))

    async def completed(self, handle):
        from tools import async_delegation as ad
        from tools.process_registry import process_registry

        await until(lambda: next((r for r in ad.list_async_delegations()
                                 if r["delegation_id"] == handle["delegation_id"]
                                 and r["status"] not in ("running", "finalizing", "stalling")), None))
        while not process_registry.completion_queue.empty():
            event = process_registry.completion_queue.get_nowait()
            if event.get("delegation_id") == handle["delegation_id"]:
                return event
        raise AssertionError("stock background completion was lost")

    async def launch(self, backend="pi"):
        from heartbeat import escalation
        from heartbeat.store import Store
        from tools import async_delegation as ad

        self.backend()
        self.addAsyncCleanup(self.release_backend)
        with self.turn(), patch("harnessrunner.prepare.guard.git_floor", return_value=None):
            handle = self.invoke({"board": self.board, "task_id": self.task, "backend": backend})
            self.assertEqual(handle.get("status"), "dispatched", handle)
            # Keep the git-version probe patched until asynchronous preflight has finished.
            received_path = self.scratch / "received"
            await until(lambda: received_path.is_file() or not ad.has_live_for_session(parent_session_id=self.owner))
            if not received_path.is_file():
                self.fail(f"backend never received work: {await self.completed(handle)}")
        received, count = json.loads(received_path.read_text())
        self.assertIn("private work content", received)
        self.assertEqual(count, 1)
        item, = escalation.active(Store(self.receipts))
        binding = item.binding
        self.assertEqual((binding.profile, binding.route, binding.owner_session),
                         ("default", self.scope.route, self.owner))
        self.assertEqual(binding.task, self.task)
        self.assertIsNotNone(self.card().worker_pid)
        self.assertGreaterEqual(self.runner._active_work_count(), 1)
        record = next(r for r in ad.list_async_delegations() if r["delegation_id"] == handle["delegation_id"])
        self.assertEqual((record["parent_session_id"], record["session_key"]), (self.owner, self.scope.route))
        self.assertIsNone(ad._records[handle["delegation_id"]]["progress_fn"])
        step_text = (self.home / "harness" / "kanban" / (handle["step_id"] + ".md")).read_text()
        for payload in (handle, record, step_text):
            text = json.dumps(payload)
            self.assertNotIn("private work content", text)
            self.assertNotIn(self.card().claim_lock, text)
        self.assertNotIn("started", handle)
        return handle

    async def stalled(self, backend):
        from gateway.kanban_watchers_common import _to_thread_process_service
        from gateway.kanban_watchers_dispatcher import (
            _KanbanDispatcher,
            _resolve_dispatcher_settings,
        )
        from heartbeat import escalation, questions, tick
        from heartbeat.delivery import dispatch
        from heartbeat.store import Store
        from hermes_cli.plugins import PluginContext, PluginManifest

        handle = await self.launch(backend)
        cfg = self.home / "config.yaml"
        data = json.loads(cfg.read_text())
        data["plugins"]["entries"]["heartbeat"] = {"allow_gateway_injection": True}
        cfg.write_text(json.dumps(data))
        ctx = PluginContext(PluginManifest(name="heartbeat", key="heartbeat", source="user"), self.manager)
        ctx.register_hook("on_kanban_dispatch_tick", lambda **kw: dispatch(ctx, **kw))
        self.addCleanup(self.manager.unload, ctx.manifest)
        stock = _KanbanDispatcher(self.kb, _resolve_dispatcher_settings({}, self.kb))
        store = Store(self.receipts)
        began = int(time.time()) - escalation.IDLE - 60
        with store.connect() as conn:
            conn.execute("UPDATE tracked_runs SET last_progress = ?, changed = ?", (began, began))
        with self.conn:
            self.conn.execute("UPDATE task_events SET created_at = ? WHERE task_id = ?", (began, self.task))

        self.assertEqual(tick.run(ctx), [])
        phase = "worker_pending" if backend == "pi" else "wake_pending"
        self.assertEqual(escalation.active(store)[0].phase, phase)
        await _to_thread_process_service(stock.tick_once_for_board, self.board)
        commands = self.scratch / "commands"
        if backend == "pi":
            self.assertEqual(commands.read_text().splitlines(), ["get_state"])
            item, = escalation.active(store)
            self.assertEqual((item.phase, item.last_progress), ("worker_wait", began))
            self.assertEqual(self.automation_rows("42"), [])
            with store.connect() as conn:
                conn.execute("UPDATE tracked_runs SET changed = changed - ?", (escalation.WINDOW,))
            self.assertEqual(tick.run(ctx), [])
            await _to_thread_process_service(stock.tick_once_for_board, self.board)
        elif commands.exists():
            self.fail("Claude received a status query despite having no safe transport")
        await until(lambda: self.turns)
        await self.join("42")
        self.assertEqual(len(self.turns), 1)
        chat, message, internal, command = self.turns[0]
        self.assertEqual((chat, internal, command), ("42", True, None))
        self.assertIn(handle["step_id"], message)
        self.assertEqual(self.automation_rows("43"), [])
        with store.connect() as conn:
            conn.execute("UPDATE tracked_runs SET changed = changed - ?", (escalation.WINDOW,))
        with patch.object(questions, "quiet", return_value=False):
            [notice] = tick.run(ctx)
            self.assertIn(self.task, notice)
            self.assertEqual(tick.run(ctx), [])
        await _to_thread_process_service(stock.tick_once_for_board, self.board)
        self.assertEqual(self.card().status, "running")
        self.assertEqual(len(self.turns), 1)
        self.assertEqual(len((self.scratch / "launches").read_text().splitlines()), 1)

    async def test_stalled_pi_queries_state_once_then_wakes_only_owner(self):
        await self.stalled("pi")

    async def test_stalled_claude_skips_status_and_wakes_only_owner(self):
        await self.stalled("claude-code")

    async def test_pi_rechecks_stock_pid_at_rpc_write(self):
        from harnessrunner.adapters.pi import PiAdapter
        from harnessrunner.runner import runner_for
        from heartbeat import escalation
        from heartbeat.messengers import probe_worker
        from heartbeat.store import Store

        await self.launch()
        item, = escalation.active(Store(self.receipts))
        runner = runner_for(item.binding.worker)
        assert runner is not None
        live = runner._active[item.binding.worker]
        run = live.run
        assert run is not None

        def swap_before_write(_adapter, _launch, _request, write):
            pid = self.card().worker_pid
            try:
                with self.conn:
                    self.conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (0, self.task))
                if write('{"type":"get_state"}'):
                    return {"success": True}
                raise ValueError("retired worker")
            finally:
                with self.conn:
                    self.conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, self.task))

        with patch.object(PiAdapter, "get_state", swap_before_write), patch.object(run, "write", return_value=True) as send:
            with self.assertRaisesRegex(ValueError, "Kanban worker ownership changed"):
                probe_worker(item.binding)
            send.assert_not_called()

    async def test_real_pi_public_launch_receipt_reload_accounting_and_exact_parent_completion(self):
        from tools import async_delegation as ad

        handle = await self.launch()
        pid = self.card().worker_pid
        # This is the same force-discovery operation as stock reload-plugins, not a detached launcher.
        await asyncio.to_thread(self.manager.discover_and_load, force=True)
        self.register_tool()
        self.assertEqual(self.card().worker_pid, pid)
        self.assertTrue(ad.has_live_for_session(parent_session_id=self.owner))
        self.assertGreaterEqual(self.runner._active_work_count(), 1)
        (self.scratch / "release").touch()
        event = await self.completed(handle)
        self.assertEqual(event["parent_session_id"], self.owner)
        self.assertNotIn("private work content", json.dumps(event))
        self.assertTrue(await self.runner._deliver_async_delegation_group([event]))
        await until(lambda: self.turns)
        await self.join("42")
        self.assertEqual({row[0] for row in self.turns}, {"42"})
        self.assertEqual(self.card().status, "ready")
        self.assertEqual(len((self.scratch / "launches").read_text().splitlines()), 1)
        durable = ad.get_durable_delegation(handle["delegation_id"])
        assert durable is not None
        self.assertEqual(durable["delivery_state"], "delivered")

    async def test_claude_completion_after_new_never_wakes_successor_or_neighbour(self):
        from gateway.platforms.event import MessageEvent
        from tools import async_delegation as ad

        handle = await self.launch("claude-code")
        # The fixture replaces the outer adapter agent handler; invoke the stock /new command handler directly.
        await self.runner._handle_reset_command(MessageEvent(text="/new", source=self.sources["42"], message_id="new"))
        successor = self.runner.session_store.lookup_by_session_key(self.scope.route)
        assert successor is not None
        self.assertNotEqual(successor.session_id, self.owner)
        self.turns.clear()
        event = await self.completed(handle)
        await self.runner._deliver_async_delegation_group([event])
        self.assertEqual(self.turns, [])
        durable = ad.get_durable_delegation(handle["delegation_id"])
        assert durable is not None
        self.assertEqual(durable["delivery_state"], "dropped")
        self.assertEqual(len((self.scratch / "launches").read_text().splitlines()), 1)

    async def test_public_preflight_failure_reports_dispatch_not_start_and_releases_manual_lane(self):
        from tools import async_delegation as ad

        self.backend()
        self.addAsyncCleanup(self.release_backend)
        with self.turn(), patch("harnessrunner.auth._probe", return_value=(1, "", "")), \
                patch("harnessrunner.prepare.guard.git_floor", return_value=None):
            handle = self.invoke()
            self.assertEqual(handle["status"], "dispatched")
            event = await self.completed(handle)
        self.assertEqual(event["status"], "error")
        self.assertNotIn("spawned", [e.kind for e in self.kb.list_events(self.conn, self.task)])
        self.assertFalse((self.scratch / "launches").exists())
        self.assertEqual(self.card().status, "ready")
        self.assertFalse(ad.has_live_for_session(parent_session_id=self.owner))


def load_tests(loader, _suite, _pattern):
    return loader.suiteClass(KanbanGatewayLifecycle(name) for name in KanbanGatewayLifecycle.__dict__
                             if name.startswith("test_"))
