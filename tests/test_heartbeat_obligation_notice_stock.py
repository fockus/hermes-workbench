"""Exercise the stock dispatcher and Telegram owner/adapter selection without network."""

# pyright: reportMissingImports=false

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(os.environ.get('HERMES_HOST_CONTRACT') == '1', 'requires pinned Hermes host')
class StockNoticeDispatch(unittest.IsolatedAsyncioTestCase):
    async def test_stock_dispatch_delivers_to_telegram_without_injecting_a_turn(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp')))
        home = root / '.hermes'
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {'HOME': str(root), 'HERMES_HOME': str(home),
                                                  'HERMES_KANBAN_HOME': str(root / 'kanban'),
                                                  'HERMES_DISABLE_LAZY_INSTALLS': '1',
                                                  'TELEGRAM_ALLOWED_USERS': '42', 'PATH': os.defpath}, clear=True))
        import heartbeat
        from gateway.config import GatewayConfig, Platform, PlatformConfig
        from gateway.kanban_watchers_common import _to_thread_process_service
        from gateway.kanban_watchers_dispatcher import (
            _KanbanDispatcher,
            _resolve_dispatcher_settings,
        )
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from gateway.status import flush_runtime_status_async
        from heartbeat import obligations, tick
        from heartbeat.obligation_evidence import Criterion
        from heartbeat.obligation_store import Owner
        from hermes_cli import kanban_db as kb
        from hermes_cli import plugins
        from hermes_cli.kanban_db_connect import connect
        from hermes_constants import pin_process_hermes_home
        from hermes_logging import _reset_queued_handlers
        from plugins.platforms.telegram.adapter import TelegramAdapter
        from telegram import Bot
        from telegram.request import HTTPXRequest
        from test_kanban_heartbeat_host import until

        pin_process_hermes_home(home)
        self.addCleanup(pin_process_hermes_home, None)
        self.addCleanup(_reset_queued_handlers)
        asyncio.get_running_loop().slow_callback_duration = 10
        runner = GatewayRunner(GatewayConfig())
        adapter = TelegramAdapter(PlatformConfig(enabled=True))
        adapter._running = True  # the transport is the only external service in this fixture
        runner.adapters = {Platform.TELEGRAM: adapter}
        await initialize_session_authority(runner, profile_id='default', instance_id='notice-fixture')
        runner._wire_adapter_handlers(adapter)
        runner._gateway_loop = asyncio.get_running_loop()
        runner._running = True
        runner._install_plugin_message_injector()

        async def shutdown():
            await adapter.cancel_background_tasks()
            runner._clear_plugin_message_injector()
            runner._running = False
            self.assertEqual(await asyncio.to_thread(runner._shutdown_executor, drain_timeout=5), 0)
            self.assertTrue(await flush_runtime_status_async())

        self.addAsyncCleanup(shutdown)
        source = adapter.build_source(chat_id='42', user_id='42', chat_type='dm')
        entry = runner.session_store.get_or_create_session(source)
        (home / 'config.yaml').write_text(json.dumps({'plugins': {'entries': {'heartbeat': {
            'allow_gateway_injection': True, 'settings': {
                'quiet_hours': {'start': '00:00', 'end': '00:00'}, 'obligation_followup': {
                    'enabled': True, 'routes': {entry.session_key: ['42']}, 'boards': [],
                },
            },
        }}}}), encoding='utf-8')
        manager = plugins.get_plugin_manager()
        manager.discover_and_load()
        manifest = plugins.PluginManifest(name='heartbeat', key='heartbeat', source='user')
        ctx = plugins.PluginContext(manifest, manager)
        heartbeat.register(ctx)
        self.addCleanup(manager.unload, manifest)
        db = obligations.ledger()
        item = db.register(owner=Owner('default', entry.session_key, entry.session_id, '42'), source='origin',
                           slot='notice-fixture', criteria=(Criterion('review', 'Synthetic'),), now=time.time()-3600)
        self.assertEqual(tick.run(ctx), [])
        connect(board=kb.DEFAULT_BOARD).close()
        dispatcher = _KanbanDispatcher(kb, _resolve_dispatcher_settings({}, kb))
        adapter._bot = Bot('42:fixture-never-sent')
        sent = AsyncMock(return_value={'message_id': 100, 'date': 0, 'chat': {'id': 42, 'type': 'private'}})
        with (patch.object(HTTPXRequest, 'post', sent),
              patch.object(ctx, 'inject_message', side_effect=AssertionError('unexpected model wake'))):
            await _to_thread_process_service(dispatcher.tick_once_for_board, kb.DEFAULT_BOARD)
            await until(lambda: getattr(db.get(item.id), 'state', None) == 'notified')
            await _to_thread_process_service(dispatcher.tick_once_for_board, kb.DEFAULT_BOARD)
        sent.assert_awaited_once()
        assert sent.await_args is not None
        self.assertTrue(sent.await_args.kwargs['url'].endswith('/sendMessage'))
        self.assertEqual(sent.await_args.kwargs['request_data'].parameters['chat_id'], 42)
        saved = db.get(item.id)
        assert saved is not None
        self.assertEqual((saved.attempts, saved.evidence), (0, ('telegram-message:100',)))
