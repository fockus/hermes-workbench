"""Owner-scoped notice delivery contracts, with a stub only at the Telegram transport."""

# pyright: reportMissingImports=false

import asyncio
import os
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SOURCES = Path(__file__).resolve().parents[1] / 'plugin-pack/sources'
HOST = os.environ.get('HERMES_HOST_CONTRACT') == '1'
ROUTE = 'agent:main:telegram:dm:42'


@unittest.skipUnless(HOST, 'requires pinned Hermes host')
class NoticeDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, 'path', [*sys.path, str(SOURCES)]))
        from gateway.config import Platform
        from gateway.session import SessionSource
        from heartbeat import obligation_notices as notices
        from heartbeat.obligation_evidence import Criterion
        from heartbeat.obligation_store import Ledger, Owner
        from telegram import Chat, Message

        self.notices = notices
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp')))
        self.ledger = Ledger(self.home / 'heartbeat.db')
        self.source = SessionSource(platform=Platform.TELEGRAM, chat_id='42', user_id='42')
        self.owner = Owner('default', ROUTE, 'original', '42')
        now = time.time() - 3600
        item = self.ledger.register(owner=self.owner, source='message', slot='test', now=now,
                                    criteria=(Criterion('review', 'Synthetic'),))
        pending = self.ledger.transition(item, 'checking', now)
        assert pending is not None
        self.item = self.ledger.transition(pending, 'needs_review', now)
        assert self.item is not None
        self.gateway_permission = True
        self.quiet = {'start': '00:00', 'end': '00:00'}
        self.routes = {ROUTE: ['42']}
        self.entry = SimpleNamespace(session_key=ROUTE, session_id='original', origin=self.source,
                                     suspended=False, resume_pending=False)
        self.started, self.ack = asyncio.Event(), asyncio.Event()
        self.sent = []
        self.reply = Message(message_id=100, date=datetime.fromtimestamp(0, UTC), chat=Chat(id=42, type='private'))
        self.lock = asyncio.Lock()
        self.waiting_for_lock = asyncio.Event()
        self.adapter = SimpleNamespace(platform=Platform.TELEGRAM, is_connected=True,
                                       _bot=SimpleNamespace(send_message=self.send_message),
                                       _chat_send_lock=self.chat_lock, _send_flood_cooldown_remaining=lambda _: None,
                                       _chat_outbound_slot_remaining=lambda _: 0, _hold_chat_outbound_slot=lambda _: None)
        self.authorized = True
        self.runner = SimpleNamespace(
            _running=True, _served_profile_for_home=lambda home: 'default' if home == self.home else None,
            _plugin_injection_accepting=lambda: True,
            _restored_source=lambda entry: entry.origin,
            _plugin_messaging_session_owned=lambda route, **_: route == ROUTE,
            _is_user_authorized_for_source=lambda source, **_: self.authorized,
            _delivery_adapter_for=lambda source: self.adapter,
            session_store=SimpleNamespace(lookup_by_session_key=lambda key: self.entry if key == ROUTE else None),
        )
        self.host = (self.runner, object())
        manager = SimpleNamespace(_gateway_message_injector=self.host, _cli_ref=None,
                                  has_tui_message_injector=False, home_path=self.home)
        self.ctx = SimpleNamespace(_manager=manager, plugin_id='heartbeat', get_config=self.config,
                                   _gateway_injection_allowed=lambda: self.gateway_permission)

    def config(self, key):
        return {'quiet_hours': self.quiet,
                'obligation_followup': {'enabled': True, 'routes': self.routes, 'boards': []}}.get(key)

    @asynccontextmanager
    async def chat_lock(self, _chat_id):
        self.waiting_for_lock.set()
        async with self.lock:
            yield

    async def send_message(self, *, chat_id, text):
        self.sent.append((str(chat_id), text))
        self.started.set()
        await self.ack.wait()
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def saved(self):
        assert self.item is not None
        saved = self.ledger.get(self.item.id)
        assert saved is not None
        return saved

    async def deliver(self):
        await self.notices.deliver_pending(self.ctx, self.host, 'default', self.ledger)

    async def test_exact_owner_is_notified_only_after_platform_receipt(self):
        first = asyncio.create_task(self.deliver())
        await asyncio.wait_for(self.started.wait(), 3)
        self.assertEqual(self.saved().state, 'notice_sending')
        await self.deliver()
        self.assertEqual([chat for chat, _ in self.sent], ['42'])
        self.ack.set()
        await first
        self.assertEqual(self.saved().state, 'notified')
        self.assertIn('telegram-message:100', self.saved().evidence)
        self.assertEqual(self.saved().attempts, 0)
        await self.deliver()
        self.assertEqual(len(self.sent), 1)

    async def test_transport_timeout_is_unconfirmed_and_not_repeated(self):
        self.reply = TimeoutError('synthetic timeout')
        self.ack.set()
        await self.deliver()
        await self.deliver()
        self.assertEqual(self.saved().state, 'notice_uncertain')
        self.assertEqual(len(self.sent), 1)

    async def test_platform_refusal_never_reads_as_a_delivery(self):
        from telegram.error import Forbidden

        self.reply = Forbidden('fixture')
        self.ack.set()
        await self.deliver()
        self.assertEqual(self.saved().state, 'notice_uncertain')
        self.assertEqual(self.saved().evidence, ())

    async def test_ack_for_another_chat_does_not_confirm_delivery(self):
        from telegram import Chat, Message

        self.reply = Message(message_id=100, date=datetime.fromtimestamp(0, UTC), chat=Chat(id=43, type='private'))
        self.ack.set()
        await self.deliver()
        self.assertEqual(self.saved().state, 'notice_uncertain')
        self.assertEqual(self.saved().evidence, ())

    async def test_cancellation_after_send_is_not_replayed(self):
        first = asyncio.create_task(self.deliver())
        await asyncio.wait_for(self.started.wait(), 3)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertEqual(self.saved().state, 'notice_uncertain')
        await self.deliver()
        self.assertEqual(len(self.sent), 1)

    async def test_restart_after_reservation_never_replays_without_a_receipt(self):
        claimed = self.ledger.transition(self.saved(), 'notice_sending', time.time())
        assert claimed is not None
        self.ack.set()
        await self.deliver()
        self.assertEqual(self.saved().state, 'notice_sending')
        self.assertEqual(self.sent, [])

    async def test_wrong_owner_quiet_hours_and_unavailable_transport_do_not_claim(self):
        self.ack.set()
        for obj, attr, value in ((self.entry, 'session_id', 'replacement'), (self.source, 'chat_id', '43'),
                                 (self.source, 'user_id', '43'), (self.source, 'chat_type', 'group'),
                                 (self.source, 'thread_id', '7'), (self.adapter, 'is_connected', False),
                                 (self, 'routes', {ROUTE: ['43']}), (self, 'gateway_permission', False),
                                 (self, 'authorized', False)):
            with self.subTest(attr=attr), patch.object(obj, attr, value):
                await self.deliver()
                self.assertEqual(self.saved().state, 'needs_review')
                self.assertEqual(self.sent, [])
        with patch.object(self.notices.questions, 'quiet', return_value=True):
            await self.deliver()
        self.assertEqual(self.saved().state, 'needs_review')
        self.assertEqual(self.sent, [])
        await self.deliver()
        self.assertEqual([chat for chat, _ in self.sent], ['42'])

    async def test_lost_authority_while_waiting_for_chat_lock_leaves_notice_pending(self):
        self.ack.set()
        async with self.lock:
            task = asyncio.create_task(self.deliver())
            await asyncio.wait_for(self.waiting_for_lock.wait(), 3)
            self.authorized = False
            self.entry.session_id = 'replacement'
        await task
        self.assertEqual(self.saved().state, 'needs_review')
        self.assertEqual(self.sent, [])

    async def test_timeout_waiting_for_chat_lock_leaves_notice_pending(self):
        self.ack.set()
        async with self.lock:
            with patch.object(self.notices, '_LOCK_TIMEOUT', 0.02):
                await asyncio.wait_for(self.deliver(), 3)
        self.assertEqual(self.saved().state, 'needs_review')
        self.assertEqual(self.sent, [])
        await self.deliver()
        self.assertEqual(self.saved().state, 'notified')

    async def test_local_pacing_and_cooldown_do_not_consume_notice(self):
        self.ack.set()
        for attr in ('_chat_outbound_slot_remaining', '_send_flood_cooldown_remaining'):
            with self.subTest(attr=attr), patch.object(self.adapter, attr, return_value=30):
                await self.deliver()
                self.assertEqual(self.saved().state, 'needs_review')
                self.assertEqual(self.sent, [])
        await self.deliver()
        self.assertEqual(self.saved().state, 'notified')

    async def test_cancelled_claim_before_transport_never_sends(self):
        self.ack.set()
        transition = self.ledger.transition

        def claim_then_cancel(item, state, now, **kwargs):
            result = transition(item, state, now, **kwargs)
            if state == 'notice_sending' and result is not None:
                self.ledger.cancel_session(self.owner.profile, self.owner.route, self.owner.session)
            return result

        with patch.object(self.ledger, 'transition', side_effect=claim_then_cancel):
            await self.deliver()
        self.assertEqual(self.saved().state, 'cancelled')
        self.assertEqual(self.sent, [])

    async def test_cron_neither_broadcasts_nor_consumes_the_notice(self):
        from heartbeat import tick

        with (patch.object(tick, '_boards', return_value=()), patch.object(tick.escalation, 'advance'),
              patch.object(tick.escalation, 'notifications', return_value=[])):
            lines = tick._pass(self.ctx, tick.Ports(deliver=tick.no_deliver), self.home)
        self.assertEqual(lines, [])
        self.assertEqual(self.saved().state, 'needs_review')
        self.assertEqual(self.sent, [])
