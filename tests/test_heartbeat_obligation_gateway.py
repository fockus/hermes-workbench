"""Stock gateway admission and delivery for obligation follow-ups."""

# pyright: reportMissingImports=false

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(os.environ.get("HERMES_HOST_CONTRACT") == "1", "requires explicit stock Hermes host")
class StockObligations(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="obligation-stock-")))
        self.home = root / ".hermes"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "HERMES_HOME": str(self.home), "HERMES_KANBAN_HOME": str(root / "kanban"),
            "HERMES_INSTALL_STATE_DIR": str(root / "install-state"), "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "DISCORD_ALLOWED_USERS": "42,43", "PATH": os.defpath,
        }, clear=True))
        import heartbeat
        import hermes_bootstrap  # noqa: F401 - activate host dependency paths
        from gateway.config import GatewayConfig, Platform, PlatformConfig
        from gateway.platforms.base import SendResult
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from hermes_cli import plugins
        from hermes_constants import pin_process_hermes_home
        from hermes_logging import _reset_queued_handlers
        from plugins.platforms.discord.adapter import DiscordAdapter

        pin_process_hermes_home(self.home)
        self.addCleanup(pin_process_hermes_home, None)
        self.addCleanup(_reset_queued_handlers)
        asyncio.get_running_loop().slow_callback_duration = 10
        self.runner = GatewayRunner(GatewayConfig(group_sessions_per_user=False))
        self.adapter = DiscordAdapter(PlatformConfig(enabled=True, typing_indicator=False,
                                                     extra={"group_sessions_per_user": False}))
        self.enterContext(patch.object(self.adapter, "gateway_runner", self.runner))
        self.runner.adapters = {Platform.DISCORD: self.adapter}
        self.authority = await initialize_session_authority(self.runner, profile_id="default", instance_id="test-owner")
        self.runner._wire_adapter_handlers(self.adapter)
        self.runner._gateway_loop = asyncio.get_running_loop()
        self.runner._running = True
        self.runner._install_plugin_message_injector()
        self.addAsyncCleanup(self.stop_gateway)
        self.enterContext(patch.object(self.adapter, "send", AsyncMock(return_value=SendResult(success=True))))
        self.source = self.adapter.build_source(chat_id="100", chat_type="channel", user_id="42")
        self.route = self.runner._session_key_for_source(self.source)
        self.endpoint = "http://127.0.0.1:9/v1"
        self.config = {
            "model": {"provider": "custom", "default": "fixture-model", "base_url": self.endpoint,
                      "api_key": "fixture-never-sent", "context_length": 128000, "streaming": False},
            "tools": {"tool_search": {"enabled": "off"}}, "platform_toolsets": {"discord": ["heartbeat", "file"]},
            "display": {"tool_progress": "off", "interim_assistant_messages": False},
            "auxiliary": {"title_generation": {"enabled": False}}, "kanban": {"auto_decompose": False},
            "plugins": {"entries": {"heartbeat": {"allow_gateway_injection": True, "settings": {
                "obligation_followup": {"enabled": True, "routes": {self.route: ["42"]}, "boards": ["default"]},
            }}}},
        }
        self.followup = self.config["plugins"]["entries"]["heartbeat"]["settings"]["obligation_followup"]
        self.write_config()
        self.manager = plugins.get_plugin_manager()
        self.manager.discover_and_load()
        self.manifest = plugins.PluginManifest(name="heartbeat", key="heartbeat", source="user")
        self.ctx = plugins.PluginContext(self.manifest, self.manager)
        heartbeat.register(self.ctx)
        self.addCleanup(self.manager.unload, self.manifest)

    def write_config(self):
        (self.home / "config.yaml").write_text(json.dumps(self.config), encoding="utf-8")

    async def stop_gateway(self):
        from gateway.status import flush_runtime_status_async

        await self.adapter.cancel_background_tasks()
        self.runner._clear_plugin_message_injector()
        self.runner._running = False
        self.assertEqual(await asyncio.to_thread(self.runner._shutdown_executor, drain_timeout=5), 0)
        self.assertTrue(await flush_runtime_status_async())

    async def drain(self):
        for _ in range(10):
            tasks = tuple({task for task in self.adapter._background_tasks | self.runner._background_tasks
                           if not task.done()} | {live.task for live in self.authority.sessions.values()
                                                 if live.task is not None and not live.task.done()})
            if not tasks:
                return
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        self.fail("stock gateway did not become idle")

    async def human(self, text, key):
        from gateway.platforms.event import MessageEvent

        await self.adapter.handle_message(MessageEvent(text=text, source=self.source, message_id=key))
        await self.drain()

    async def test_stock_gateway_uses_exact_owner_and_honors_controls(self):
        import httpx
        from gateway.kanban_watchers_common import _to_thread_process_service
        from gateway.kanban_watchers_dispatcher import (
            _KanbanDispatcher,
            _resolve_dispatcher_settings,
        )
        from gateway.platforms.event import MessageEvent
        from heartbeat import (
            delivery,
            obligation_review,
            obligation_wake,
            obligations,
            tick,
        )
        from heartbeat.obligation_evidence import Criterion
        from heartbeat.obligation_store import INTERVAL
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect
        from test_kanban_heartbeat_host import until

        requests, registered = [], []
        clock = [10000.0]
        progress_time = clock[0] + INTERVAL + 1
        artifact = self.home.parent / "intermediate.txt"
        now = SimpleNamespace(time=lambda: clock[0])

        def inference(_transport, request):
            self.assertEqual(str(request.url), self.endpoint + "/chat/completions")
            body = json.loads(request.content)
            is_greeting = body["messages"][-1].get("content") == "Hello"
            if not is_greeting:
                requests.append(body)
            number = len(requests) + 1
            message = {"role": "assistant", "content": "Greetings."}
            if not is_greeting and number == 2:
                self.assertIn(obligations.NAME, [entry["function"]["name"] for entry in body["tools"]])
                args = {"action": "register", "slot": "answer", "criteria": [
                    {"kind": "delivery", "label": "same-session-result"}]}
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call-fixture", "type": "function", "function": {"name": obligations.NAME,
                                                                         "arguments": json.dumps(args)}}]}
            elif number == 3:
                registered.append(json.loads(body["messages"][-1]["content"]))
                clock[0] = progress_time
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call-write", "type": "function", "function": {"name": "write_file", "arguments": json.dumps(
                        {"path": str(artifact), "content": "fixture intermediate result"})}}]}
            elif number == 4:
                self.assertIs(json.loads(body["messages"][-1]["content"]).get("verified"), True)
                clock[0] += 5
                message["content"] = "Not yet finished. I will provide the fixture answer."
            elif number == 5:
                key = registered[0]["id"]
                self.assertIn(f"[heartbeat obligation] {key}", str(body["messages"][-1]["content"]))
                message["content"] = registered[0]["result_marker"] + "\nThe fixture answer is six."
            return httpx.Response(200, json={"id": f"fixture-{number}", "created": 1, "model": "fixture-model",
                                            "object": "chat.completion", "choices": [{"index": 0,
                                            "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                                            "message": message}]})

        connect(board=kb.DEFAULT_BOARD).close()
        stock = _KanbanDispatcher(kb, _resolve_dispatcher_settings({}, kb))

        async def dispatch():
            await _to_thread_process_service(stock.tick_once_for_board, kb.DEFAULT_BOARD)

        with (patch.object(httpx.HTTPTransport, "handle_request", inference), patch.object(tick, "time", now),
              patch.object(obligations, "time", now), patch.object(delivery, "time", now),
              patch.object(obligation_review, "_invoke", side_effect=AssertionError("machine case called reviewer")) as judge):
            await self.human("Hello", "chat-1")
            self.assertFalse(obligations.ledger().path.exists())
            await self.human("Please deliver a saved answer with the fixture value", "chat-2")
            self.assertIn("id", registered[0], registered)
            db = obligations.ledger()
            item = db.get(registered[0]["id"])
            assert item is not None
            self.assertEqual(item.source, "chat-2")
            self.assertFalse(self.runner._is_session_running(self.route))
            self.assertEqual(artifact.read_text(), "fixture intermediate result")
            with self.subTest("trusted tool progress delays the first wake"):
                clock[0] = progress_time + INTERVAL - 1
                self.assertEqual(db.due(item.owner.profile, clock[0]), [])
                self.assertEqual(item.due, progress_time + INTERVAL)
            clock[0] = item.due + 1
            self.assertEqual(tick.run(self.ctx), [])
            with patch("tools.approval.has_blocking_approval", return_value=True):
                await dispatch()
                self.assertEqual(db.get(item.id), item)
                self.assertEqual(len(requests), 3)
            await dispatch()
            await until(lambda: len(requests) >= 4)
            await self.drain()
            checked = db.get(item.id)
            assert checked is not None
            self.assertEqual((checked.owner, checked.attempts), (item.owner, 1))
            clock[0] = checked.due + 1
            self.assertEqual(tick.run(self.ctx), [])
            await dispatch()
            done = db.get(item.id)
            assert done is not None
            self.assertEqual(done.state, "done")

            from heartbeat import register

            stopped = db.register(owner=item.owner, source=item.source, slot="stop", now=10000, criteria=item.criteria)
            self.followup["enabled"] = False
            self.write_config()
            self.manager.unload(self.manifest)
            register(self.ctx)
            await self.human("/stop", "chat-stop")
            self.followup["enabled"] = True
            self.write_config()
            self.manager.unload(self.manifest)
            register(self.ctx)
            with self.subTest("stop survives disabling and re-enabling the plugin setting"):
                self.assertEqual(db.get(stopped.id), replace(stopped, state="cancelled", version=stopped.version + 1))
                self.assertEqual(tick.run(self.ctx), [])
                await dispatch()
                self.assertEqual(len(requests), 4)
            db.cancel_session(item.owner.profile, item.owner.route, item.owner.session)

            def change_card(_ctx, session_id, stamp):
                from gateway.session_context import _SESSION_TURN_EVENT

                event = _SESSION_TURN_EVENT.get()
                if getattr(event, "internal", False) and obligation_wake.is_wake(event.text):
                    with closing(connect(board=kb.DEFAULT_BOARD)) as board, board:
                        board.execute("UPDATE tasks SET status='review' WHERE id=?", (card_id,))
                    seen.append(True)
                return observe(_ctx, session_id, stamp)

            with closing(connect(board=kb.DEFAULT_BOARD)) as board:
                card_id = kb.create_task(board, title="Fixture PR", session_id=item.owner.session, board=kb.DEFAULT_BOARD)
            snap = obligations.card_snapshot(kb.DEFAULT_BOARD, card_id, item.owner)
            assert snap is not None
            linked = db.register(owner=item.owner, source=item.source, slot="pr", now=10000, board=kb.DEFAULT_BOARD,
                                 task=card_id, board_identity=snap[0], criteria=(Criterion("check", "kanban-pr", "a" * 40),))
            observe, seen = obligation_wake.observe, []
            with self.subTest("review placed between reservation and Start blocks the wake"):
                self.assertEqual(tick.run(self.ctx), [])
                with patch.object(obligation_wake, "observe", side_effect=change_card):
                    await dispatch()
                    await until(lambda: bool(seen))
                    await self.drain()
                card_item = db.get(linked.id)
                assert card_item is not None
                self.assertEqual((card_item.attempts, len(requests)), (0, 4))
            db.cancel_session(item.owner.profile, item.owner.route, item.owner.session)
            rotated = db.register(owner=item.owner, source=item.source, slot="new", now=10000, criteria=item.criteria)
            await self.runner._handle_reset_command(MessageEvent(text="/new", source=self.source, message_id="chat-new"))
            entry = self.runner.session_store.lookup_by_session_key(self.route)
            assert entry is not None
            self.assertNotEqual(entry.session_id, item.owner.session)
            self.assertEqual(tick.run(self.ctx), [])
            await dispatch()
            guarded = db.get(rotated.id)
            assert guarded is not None
            self.assertEqual((guarded.state, guarded.attempts, len(requests)), ("needs_review", 0, 4))
            judge.assert_not_called()
