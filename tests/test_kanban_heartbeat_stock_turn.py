"""Offline stock Discord runner and AIAgent admission contract (HERMES_HOST_CONTRACT=1)."""

# pyright: reportMissingImports=false

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

TOOL = "harness_delegate_kanban"
OWNER = "42"
OTHER = "43"
CHAT = "100"
ENDPOINT = "http://127.0.0.1:9/v1"
REPLY = "Fixture turn completed."


@unittest.skipUnless(os.environ.get("HERMES_HOST_CONTRACT") == "1", "requires explicit stock Hermes host")
class StockKanbanTurn(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="kanban-stock-")))
        self.home = root / ".hermes"
        self.home.mkdir()
        self.workspace = root / "workspace"
        (self.workspace / ".memory-bank").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "HERMES_HOME": str(self.home), "HERMES_KANBAN_HOME": str(root / "kanban"),
            "HERMES_INSTALL_STATE_DIR": str(root / "install-state"), "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "DISCORD_ALLOWED_USERS": f"{OWNER},{OTHER}", "PATH": os.defpath,
        }, clear=True))

    async def asyncSetUp(self):
        import hermes_bootstrap  # noqa: F401 - activate before external dependencies
        from gateway.config import GatewayConfig, Platform, PlatformConfig
        from gateway.platforms.base import SendResult
        from gateway.run import GatewayRunner
        from hermes_cli import kanban_db as kb
        from hermes_cli import plugins
        from hermes_cli.kanban_db_connect import connect
        from plugins.platforms.discord.adapter import DiscordAdapter
        from tools.registry import registry

        asyncio.get_running_loop().slow_callback_duration = 10
        self.runner = GatewayRunner(GatewayConfig(group_sessions_per_user=False))
        self.adapter = DiscordAdapter(PlatformConfig(enabled=True, typing_indicator=False,
                                                     extra={"group_sessions_per_user": False}))
        self.enterContext(patch.object(self.adapter, "gateway_runner", self.runner))
        self.runner.adapters = {Platform.DISCORD: self.adapter}
        self.runner._wire_adapter_handlers(self.adapter)
        self.runner._gateway_loop = asyncio.get_running_loop()
        self.runner._running = True
        self.runner._install_plugin_message_injector()
        self.addAsyncCleanup(self.stop_gateway)
        self.send = AsyncMock(return_value=SendResult(success=True, message_id="fixture-only"))
        self.enterContext(patch.object(self.adapter, "send", self.send))

        self.kb, self.board = kb, kb.DEFAULT_BOARD
        self.conn = self.enterContext(closing(connect(board=self.board)))
        self.sources = {actor: self.adapter.build_source(chat_id=CHAT, chat_type="channel", user_id=actor)
                        for actor in (OWNER, OTHER)}
        self.route = self.runner._session_key_for_source(self.sources[OWNER])
        self.assertEqual(self.runner._session_key_for_source(self.sources[OTHER]), self.route)
        self.assertEqual(self.runner._served_profile_for_home(self.home), "default")
        plugin = "harness-runner"
        (self.home / "config.yaml").write_text(json.dumps({
            "model": {"provider": "custom", "default": "fixture-model", "base_url": ENDPOINT,
                      "api_key": "fixture-never-sent", "context_length": 128000, "streaming": False},
            "tools": {"tool_search": {"enabled": "off"}},
            "platform_toolsets": {"discord": ["harness"]},
            "display": {"tool_progress": "off", "interim_assistant_messages": False},
            "auxiliary": {"title_generation": {"enabled": False}},
            "kanban": {"auto_decompose": False},
            "plugins": {"entries": {plugin: {"settings": {"kanban_delegation": {
                "enabled": True, "profile": "default", "route": self.route, "actor": OWNER,
                "board": self.board, "workspace": str(self.workspace), "pi_model": "openai-codex/fixture-model",
            }}}}},
        }), encoding="utf-8")
        self.manager = plugins.get_plugin_manager()
        self.manager.discover_and_load()
        manifest = plugins.PluginManifest(name=plugin, key=plugin, source="user")
        import harnessrunner

        ctx = plugins.PluginContext(manifest, self.manager)
        with patch.object(harnessrunner, "_check_clis"):
            harnessrunner.register(ctx)
        self.observed = {}
        ctx.register_hook("pre_tool_call", self.observe_turn)
        self.addCleanup(self.manager.unload, manifest)
        self.assertIsNotNone(registry.get_entry(TOOL, scope=self.manager.scope_key))

    def observe_turn(self, *, tool_name, args, **_):
        if tool_name != TOOL:
            return
        from agent.subagent_lifecycle import get_active_subagent_parent
        from gateway.session_context import (
            _SESSION_TURN_EVENT,
            bound_session_key,
            get_session_env,
        )
        from gateway.session_identity import identity_of
        from run_agent import AIAgent

        route, event = bound_session_key(), _SESSION_TURN_EVENT.get()
        parent = get_active_subagent_parent()
        turn = self.runner._sessions[route].turn
        identity = identity_of(event.source)
        self.observed[args["task_id"]] = {
            "route": route, "actor": get_session_env("HERMES_SESSION_ACTOR_ID"),
            "bound_profile": get_session_env("HERMES_SESSION_PROFILE"), "source_profile": event.source.profile,
            "runtime_profile": identity.runtime_profile if identity else None,
            "stock_turn": isinstance(parent, AIAgent) and turn.agent is parent and turn.running_event() is event
            and turn.started_ts > 0 and not event.internal and event._heartbeat_execution_started,
        }

    async def stop_gateway(self):
        from gateway.status import flush_runtime_status_async

        await self.adapter.cancel_background_tasks()
        self.runner._clear_plugin_message_injector()
        self.runner._running = False
        self.assertEqual(await asyncio.to_thread(self.runner._shutdown_executor, drain_timeout=5), 0)
        self.assertTrue(await flush_runtime_status_async())

    def card(self):
        return self.kb.create_task(self.conn, board=self.board, title="Fixture only", assignee="harness:manual",
                                   workspace_kind="dir", workspace_path=str(self.workspace))

    async def ask(self, actor, card_id):
        import httpx
        from gateway.platforms.event import MessageEvent

        requests, tool_results = [], []

        def inference(_transport, request):
            self.assertEqual(str(request.url), ENDPOINT + "/chat/completions")
            body = json.loads(request.content)
            requests.append(body)
            tool = len(requests) == 1
            if tool:
                self.assertIn(TOOL, [item["function"]["name"] for item in body["tools"]])
            else:
                self.assertEqual(len(requests), 2)
                tool_results.append(json.loads(body["messages"][-1]["content"]))
                self.assertEqual(body["messages"][-1]["role"], "tool")
            self.assertFalse(body.get("stream"))
            call = {"id": f"call-{card_id}", "type": "function", "function": {"name": TOOL,
                    "arguments": json.dumps({"board": self.board, "task_id": card_id, "backend": "pi"})}}
            message = {"role": "assistant", "content": None if tool else REPLY}
            if tool:
                message["tool_calls"] = [call]
            choice = {"index": 0, "finish_reason": "tool_calls" if tool else "stop"}
            base = {"id": "fixture-completion", "created": 1, "model": "fixture-model"}
            return httpx.Response(200, json={**base, "object": "chat.completion",
                                            "choices": [{**choice, "message": message}]})

        event = MessageEvent(text=f"Delegate the fixture card {card_id}", source=self.sources[actor],
                             message_id=f"fixture-{actor}")
        with patch.object(httpx.HTTPTransport, "handle_request", inference):
            await self.adapter.handle_message(event)
            self.assertTrue(event._gateway_accepted)
            tasks = tuple(self.adapter._background_tasks)
            self.assertTrue(tasks)
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
        self.assertEqual(len(requests), 2, self.send.call_args_list)
        self.assertEqual(len(tool_results), 1, tool_results)
        evidence = self.observed.get(card_id, {})
        self.assertTrue(evidence.get("stock_turn"), evidence)
        self.assertEqual((evidence["actor"], evidence["route"], evidence["runtime_profile"]),
                         (actor, self.route, "default"), evidence)
        self.assertEqual((evidence["bound_profile"], evidence["source_profile"]), ("", None))
        return tool_results[0]

    async def test_stock_owner_claims_and_other_allowlisted_actor_on_same_route_does_not(self):
        from harnessrunner import kanban_tool

        owner_card, other_card = self.card(), self.card()
        with patch.object(kanban_tool, "_dispatch", return_value={"status": "dispatched", "delegation_id": "fixture"}) as dispatch:
            with self.subTest(actor="configured owner"):
                result = await self.ask(OWNER, owner_card)
                self.assertEqual(result.get("status"), "dispatched", (result, self.observed[owner_card]))
                dispatch.assert_called_once()
                grant = dispatch.call_args.args[0]
                entry = self.runner.session_store.lookup_by_session_key(self.route)
                assert entry is not None
                self.assertEqual(grant.owner, ("default", self.route, entry.session_id))
                self.assertEqual(result["step_id"], grant.step_id)
                claimed = self.kb.get_task(self.conn, owner_card)
                assert claimed is not None
                self.assertEqual((claimed.status, claimed.claim_lock), ("running", grant.claim))
                self.assertEqual([e.kind for e in self.kb.list_events(self.conn, owner_card)], ["created", "claimed"])
            with self.subTest(actor="host-allowlisted but not the configured owner"):
                count = dispatch.call_count
                self.assertEqual(await self.ask(OTHER, other_card), {"error": "Kanban delegation denied"})
                self.assertEqual(dispatch.call_count, count)
                unclaimed = self.kb.get_task(self.conn, other_card)
                assert unclaimed is not None
                self.assertEqual((unclaimed.status, unclaimed.claim_lock), ("ready", None))
                self.assertEqual([e.kind for e in self.kb.list_events(self.conn, other_card)], ["created"])
