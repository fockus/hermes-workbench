"""Isolated stock Hermes transport probe; opt in with HERMES_HOST_CONTRACT=1.

Put the chosen host and its dependencies on PYTHONPATH; run without network.
"""

# The host is injected by the proof runner, not installed in the Workbench project.
# pyright: reportMissingImports=false

import asyncio
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

PLUGIN = "kanban-heartbeat-host-probe"
WAKE = "[kanban heartbeat] inspect stalled run test/fixture/7"
OUTBOX_WRITE = """
import os, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('CREATE TABLE outbox (route TEXT, content TEXT, writer INTEGER)')
    db.execute('INSERT INTO outbox VALUES (?, ?, ?)', (*sys.argv[2:], os.getpid()))
"""


def gateway_wait():
    """The blocking approval wait: ``tools/approval_gateway_wait`` on older hosts, ``approval.gateway_wait`` after the move."""
    for name in ("approval.gateway_wait", "tools.approval_gateway_wait"):
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        wait = getattr(module, "_await_gateway_decision", None)
        if wait is not None:
            return wait
    raise ImportError("this host exposes no blocking gateway approval wait")


async def until(predicate):
    async with asyncio.timeout(10):
        while not (value := predicate()):
            await asyncio.sleep(0.01)
        return value


@unittest.skipUnless(os.environ.get("HERMES_HOST_CONTRACT") == "1", "requires explicit stock Hermes host")
class HeartbeatHostContract(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="heartbeat-host-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.home = self.scratch / "home" / ".hermes"
        self.home.mkdir(parents=True)
        self.env = {
            "HOME": str(self.home.parent),
            "HERMES_HOME": str(self.home),
            "HERMES_KANBAN_HOME": str(self.scratch / "kanban"),
            "HERMES_INSTALL_STATE_DIR": str(self.scratch / "install-state"),
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "DISCORD_ALLOWED_USERS": "42,43",
            "TMPDIR": str(self.scratch),
            "PATH": os.defpath,
        }
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.configure(consent=True)

    def configure(self, *, consent):
        # JSON is a subset of YAML. Never load a real profile configuration.
        (self.home / "config.yaml").write_text(json.dumps({
            "kanban": {"auto_decompose": False},
            "plugins": {"entries": {PLUGIN: {"allow_gateway_injection": consent}}},
        }), encoding="utf-8")

    async def asyncSetUp(self):
        import hermes_bootstrap  # noqa: F401 - activate before external dependencies
        from gateway.config import GatewayConfig, Platform, PlatformConfig
        from gateway.platforms.base import SendResult
        from gateway.platforms.event import MessageEvent
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from gateway.session_results import execution_result
        from hermes_cli import plugins
        from plugins.platforms.discord.adapter import DiscordAdapter

        self.turns, self.sends = [], []
        self.routes, self.sources = {}, {}
        self.release = asyncio.Event()
        self.waiting = asyncio.Event()
        self.finished = asyncio.Event()
        self.approval_outcome = None
        self.runner = runner = GatewayRunner(GatewayConfig())
        self.adapter = adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fixture", typing_indicator=False))

        asyncio.get_running_loop().slow_callback_duration = 10

        async def send(chat_id, content, reply_to=None, metadata=None):
            self.sends.append((str(chat_id), content))
            return SendResult(success=True, message_id="fixture-only")

        async def turn(event, source, _quick_key, run_generation):
            self.turns.append((source.chat_id, event.text, event.internal, event.get_command()))
            if event.text == "hold active turn":
                self.waiting.set()
                await self.release.wait()
                self.finished.set()
            if event.text == "hold for human approval":
                _await_gateway_decision = gateway_wait()

                loop = asyncio.get_running_loop()
                self.approval_outcome = await asyncio.to_thread(
                    _await_gateway_decision, _quick_key,
                    lambda _: loop.call_soon_threadsafe(self.waiting.set),
                    {"command": "fixture-only", "pattern_key": "fixture-only"},
                )
            reply = "" if event.text.startswith("seed ") else "test response"
            result = execution_result.get()
            if result is not None:
                result["result"] = {"final_response": reply, "messages": []}
            return reply

        self.adapter.send = send
        runner._handle_message_with_agent = turn
        self.enterContext(patch.object(adapter, "gateway_runner", runner))
        runner.adapters = {Platform.DISCORD: adapter}
        self.authority = await initialize_session_authority(runner, profile_id="default", instance_id="test-owner")
        runner._wire_adapter_handlers(adapter)
        runner._gateway_loop = asyncio.get_running_loop()
        runner._running = True
        runner._install_plugin_message_injector()
        self.addAsyncCleanup(self.stop_gateway)
        self.manager = plugins.get_plugin_manager()
        self.manager.discover_and_load()
        manifest = plugins.PluginManifest(name=PLUGIN, key=PLUGIN, source="user")
        self.ctx = plugins.PluginContext(manifest, self.manager)
        for chat in ("42", "43"):
            source = adapter.build_source(chat_id=chat, chat_type="dm", user_id=chat)
            self.sources[chat] = source
            self.routes[chat] = runner.session_store._generate_session_key(source)
            await adapter.handle_message(MessageEvent(text="seed " + chat, source=source, message_id="seed-" + chat))
            await self.join(chat)
        self.assertNotEqual(self.routes["42"], self.routes["43"])
        self.assertNotEqual(self.session("42"), self.session("43"))
        self.turns.clear()
        self.sends.clear()

    def session(self, chat):
        entry = self.runner.session_store.lookup_by_session_key(self.routes[chat])
        assert entry is not None
        return self.authority.logical_owner(entry.session_id)

    async def join(self, chat):
        def drain():
            entry = self.runner.session_store.lookup_by_session_key(self.routes[chat])
            if entry is None:
                return None
            live = self.authority.sessions.get(self.authority.logical_owner(entry.session_id))
            return live.task if live is not None else None

        task = await until(drain)
        await asyncio.wait_for(asyncio.shield(task), timeout=10)

    async def stop_gateway(self):
        from gateway.status import flush_runtime_status_async
        from tools.approval import resolve_gateway_approval

        self.runner._clear_plugin_message_injector()
        self.release.set()
        for route in self.routes.values():
            resolve_gateway_approval(route, "deny")
        tasks = [live.task for live in self.authority.sessions.values() if live.task is not None]
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
        self.runner._running = False
        self.assertTrue(await flush_runtime_status_async())

    async def start_held_turn(self, text):
        from gateway.platforms.event import MessageEvent

        await self.adapter.handle_message(MessageEvent(text=text, source=self.sources["42"], message_id="hold"))
        await asyncio.wait_for(self.waiting.wait(), timeout=10)

    def automation_rows(self, chat):
        from gateway.session_authority import admission_row
        from gateway.session_persistence import authority_persistence

        rows = authority_persistence(self.authority).admissions.list(
            session_id=self.session(chat), pending_only=False,
        )
        return [row for record in rows if (row := admission_row(record)) is not None
                and row["principal_id"].startswith("automation:")]

    async def test_embedded_idle_tick_routes_post_lock_outbox_to_exact_busy_session(self):
        from gateway.kanban_watchers_common import _to_thread_process_service
        from gateway.kanban_watchers_dispatcher import (
            _KanbanDispatcher,
            _resolve_dispatcher_settings,
        )
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli import kanban_db_dispatch as kbd

        await self.start_held_turn("hold active turn")
        outbox = self.scratch / "outbox.db"
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-I", "-S", "-B", "-c", OUTBOX_WRITE, str(outbox), self.routes["42"], WAKE],
            cwd=self.scratch, env=self.env, stdin=subprocess.DEVNULL, check=True, timeout=10,
        )
        observations, accepted = [], []

        def observe(*, board, profile_name, dry_run, outcome, result):
            with kbc._dispatch_tick_lock(kb.kanban_db_path(board)) as acquired:
                observations.append((board, profile_name, dry_run, outcome, acquired, result))
            # Dry run is surfaced by the host; the observer must decline it.
            if dry_run or not self.manager.has_gateway_message_injector:
                return
            with closing(sqlite3.connect(outbox.as_uri() + "?mode=ro", uri=True)) as db:
                route, text, writer = db.execute("SELECT route, content, writer FROM outbox").fetchone()
            accepted.append((writer, self.ctx.inject_message(text, session_key=route)))

        self.ctx.register_hook("on_kanban_dispatch_tick", observe)

        def direct_tick(dry_run):
            with closing(kbc.connect(board=kb.DEFAULT_BOARD)) as board:
                return kbd.dispatch_once(board, board=kb.DEFAULT_BOARD, dry_run=dry_run)

        dry = await asyncio.to_thread(direct_tick, True)
        self.runner._clear_plugin_message_injector()
        standalone = await asyncio.to_thread(direct_tick, False)
        self.assertEqual(observations, [
            (kb.DEFAULT_BOARD, "default", True, "idle", True, dry),
            (kb.DEFAULT_BOARD, "default", False, "idle", True, standalone),
        ])
        self.assertEqual(accepted, [])
        self.assertEqual(self.automation_rows("42"), [])

        # Exactly the per-board stock work that the gateway watcher offloads.
        self.runner._install_plugin_message_injector()
        dispatcher = _KanbanDispatcher(kb, _resolve_dispatcher_settings({}, kb))
        tick = await _to_thread_process_service(dispatcher.tick_once_for_board, kb.DEFAULT_BOARD)
        self.assertIsNotNone(tick)
        self.assertEqual(observations[2:], [(kb.DEFAULT_BOARD, "default", False, "idle", True, tick)])
        [(writer, queued)] = accepted
        self.assertNotEqual(writer, os.getpid())
        self.assertIs(queued, True)
        await until(lambda: bool(self.automation_rows("42")))
        self.assertEqual([row["status"] for row in self.automation_rows("42")], ["queued"])
        self.assertEqual(self.automation_rows("43"), [])
        self.assertEqual(self.turns, [("42", "hold active turn", False, None)])
        self.assertFalse(self.finished.is_set())
        self.assertEqual(self.sends, [])

        self.release.set()
        await self.join("42")
        self.assertTrue(self.finished.is_set())
        self.assertEqual(self.turns[1:], [("42", WAKE, True, None)])
        self.assertTrue(all(chat == "42" for chat, _ in self.sends))
        self.assertEqual(self.automation_rows("43"), [])

    async def test_consent_denied_does_not_enqueue(self):
        self.configure(consent=False)
        self.assertIs(self.ctx.inject_message(WAKE, session_key=self.routes["42"]), False)
        self.assertEqual(self.automation_rows("42"), [])
        self.assertEqual(self.automation_rows("43"), [])
        self.assertEqual(self.turns, [])

    def assert_approval_denied(self):
        outcome = self.approval_outcome
        assert isinstance(outcome, dict)
        self.assertEqual(outcome.get("choice"), "deny")

    def deliver_fixture_wake(self, route):
        from tools.approval import has_blocking_approval

        if route != self.routes["42"]:
            return "unowned"
        if has_blocking_approval(route):
            return "deferred"
        return "scheduled" if self.ctx.inject_message(WAKE, session_key=route) else "refused"

    async def test_pending_approval_defers_until_human_answers(self):
        from tools.approval import (
            get_pending_gateway_approval,
            resolve_gateway_approval,
        )

        await self.start_held_turn("hold for human approval")
        route = self.routes["42"]
        prompt = get_pending_gateway_approval(route)
        self.assertIsNotNone(prompt)
        with patch.object(self.ctx, "inject_message", wraps=self.ctx.inject_message) as inject:
            self.assertEqual(await asyncio.to_thread(self.deliver_fixture_wake, route), "deferred")
            self.assertEqual(await asyncio.to_thread(self.deliver_fixture_wake, self.routes["43"]), "unowned")
            inject.assert_not_called()
            self.assertEqual(get_pending_gateway_approval(route), prompt)
            self.assertIsNone(self.approval_outcome)
            self.assertEqual(self.turns, [("42", "hold for human approval", False, None)])
            self.assertEqual(self.automation_rows("42"), [])
            self.assertEqual(self.automation_rows("43"), [])

            self.assertEqual(resolve_gateway_approval(route, "deny"), 1)
            await self.join("42")
            self.assert_approval_denied()
            self.assertIsNone(get_pending_gateway_approval(route))
            self.assertEqual(await asyncio.to_thread(self.deliver_fixture_wake, route), "scheduled")
            inject.assert_called_once_with(WAKE, session_key=route)
        await until(lambda: len(self.turns) == 2)
        await self.join("42")
        self.assertEqual(self.turns[1:], [("42", WAKE, True, None)])
        self.assertEqual(len(self.automation_rows("42")), 1)
        self.assertEqual(self.automation_rows("43"), [])

    async def test_approval_opened_after_preflight_never_consumes_the_status_event(self):
        from tools.approval import (
            get_pending_gateway_approval,
            has_blocking_approval,
            resolve_gateway_approval,
        )

        route = self.routes["42"]
        self.assertFalse(has_blocking_approval(route))
        # Force the race: the existing turn requests approval after the consumer's read,
        # before the scheduled callback admits the already-constructed, inert status text.
        await self.start_held_turn("hold for human approval")
        prompt = get_pending_gateway_approval(route)
        self.assertIsNotNone(prompt)
        self.assertTrue(self.ctx.inject_message(WAKE, session_key=route))
        await until(lambda: bool(self.automation_rows("42")))
        self.assertEqual([row["status"] for row in self.automation_rows("42")], ["queued"])
        self.assertEqual(get_pending_gateway_approval(route), prompt)
        self.assertIsNone(self.approval_outcome)
        self.assertEqual(self.turns, [("42", "hold for human approval", False, None)])
        self.assertEqual(self.automation_rows("43"), [])

        self.assertEqual(resolve_gateway_approval(route, "deny"), 1)
        await self.join("42")
        self.assert_approval_denied()
        self.assertEqual(self.turns[1:], [("42", WAKE, True, None)])
        self.assertEqual(len(self.automation_rows("42")), 1)
        self.assertEqual(self.automation_rows("43"), [])
