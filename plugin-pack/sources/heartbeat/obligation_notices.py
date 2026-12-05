"""Send manual-review notices through the serving gateway, never through cron fan-out."""

# Hermes supplies its host modules at runtime.
# pyright: reportMissingImports=false

from __future__ import annotations

import asyncio
import logging
import re
import time
from concurrent.futures import Future
from datetime import timedelta

from . import questions
from .delivery import _serving
from .obligation_store import Ledger, Obligation, Owner
from .obligations import scope
from .store import Store
from .tick import Tick

log = logging.getLogger(__name__)
_MESSAGE_ID = re.compile(r"[1-9][0-9]{0,18}")
_SEND_TIMEOUT = 30
_LOCK_TIMEOUT = 1


def _target(ctx, host, profile: str, route: str):
    from gateway.config import Platform

    serving = _serving(ctx._manager)
    if serving is None or serving[0] is not host or serving[1] != profile or not ctx._gateway_injection_allowed():
        return None
    runner = host[0]
    if not runner._plugin_injection_accepting():
        return None
    allowed = scope(ctx)
    if allowed is None or route not in allowed.routes:
        return None
    entry = runner.session_store.lookup_by_session_key(route)
    if entry is None or entry.session_key != route or entry.suspended or entry.resume_pending:
        return None
    source = runner._restored_source(entry)
    if source is None or source.platform != Platform.TELEGRAM or source.chat_type != 'dm' or source.thread_id:
        return None
    actor = str(source.user_id or '')
    owner = Owner(profile, route, entry.session_id, actor)
    route_parts = route.split(':')
    if (not _MESSAGE_ID.fullmatch(actor) or str(source.chat_id) != actor or not entry.session_id
            or len(route_parts) != 5 or route_parts[0] != 'agent' or route_parts[2:] != ['telegram', 'dm', actor]
            or not allowed.allows(owner)
            or not runner._plugin_messaging_session_owned(route, plugin_home=ctx._manager.home_path,
                                                         plugin_id=ctx.plugin_id)
            or not runner._is_user_authorized_for_source(source, allow_adapter_delegation=False)):
        return None
    adapter = runner._delivery_adapter_for(source)
    if adapter is None or adapter.platform != Platform.TELEGRAM or not adapter.is_connected:
        return None
    return owner, adapter, allowed.boards


def _receipt(result, recipient: int) -> str:
    from telegram import Message

    if not isinstance(result, Message) or result.chat.id != recipient or result.chat.type != 'private':
        return ''
    key = str(result.message_id)
    return key if _MESSAGE_ID.fullmatch(key) else ''


async def _send_once(adapter, bot, item: Obligation) -> str:
    from telegram.error import RetryAfter

    actor = int(item.owner.actor)
    text = f"Обязательство {item.id}: требуется ручная проверка; автоматических попыток больше нет."
    try:
        async with asyncio.timeout(_SEND_TIMEOUT):
            # This is the serving adapter's existing bot. The generic send path can wait, retry, or follow a replacement.
            return _receipt(await bot.send_message(chat_id=actor, text=text), actor)
    except RetryAfter as exc:
        wait = exc.retry_after
        adapter._record_send_flood_cooldown(actor, wait.total_seconds() if isinstance(wait, timedelta) else wait)
    except Exception:  # noqa: BLE001 - do not leak transport errors or repeat an ambiguous request
        log.warning('Heartbeat notice transport returned no confirmed delivery')
    return ''


def _ready(tick: Tick, host, item: Obligation, adapter, bot) -> bool:
    owner = item.owner
    target = _target(tick.ctx, host, owner.profile, owner.route)
    if (target is None or target[0] != owner or target[1] is not adapter
            or (item.board and item.board not in target[2]) or questions.quiet(tick, time.time())):
        return False
    return (adapter._bot is bot and not getattr(adapter, '_send_path_degraded', False)
            and adapter._send_flood_cooldown_remaining(owner.actor) is None
            and adapter._chat_outbound_slot_remaining(owner.actor) <= 0)


async def _deliver_item(tick: Tick, host, db: Ledger, item: Obligation, adapter) -> bool:
    bot = getattr(adapter, '_bot', None)
    if bot is None:
        return False
    try:
        async with asyncio.timeout(_LOCK_TIMEOUT) as lock_deadline, adapter._chat_send_lock(item.owner.actor):
            lock_deadline.reschedule(None)
            if not _ready(tick, host, item, adapter, bot):
                return False
            # No await or SQLite lock-wait between reserving, re-reading the exact claim, and handing off to Telegram.
            claimed = db.transition(item, 'notice_sending', time.time(), timeout=0)
            if claimed is None:
                return False
            started, message_id = False, ''
            try:
                if db.get(claimed.id, timeout=0) != claimed:
                    return False
                adapter._hold_chat_outbound_slot(item.owner.actor)
                started = True
                message_id = await _send_once(adapter, bot, claimed)
            finally:
                state = ('notified' if message_id else 'notice_uncertain') if started else 'needs_review'
                refs = (*claimed.evidence, f'telegram-message:{message_id}') if message_id else ()
                await asyncio.to_thread(db.transition, claimed, state, time.time(), evidence=refs)
            return True
    except TimeoutError:
        return False  # bounded local lock wait expired before the claim and before any send


async def deliver_pending(ctx, host, profile: str, db: Ledger) -> None:
    from hermes_cli.plugins import _plugin_home_scope

    with _plugin_home_scope(ctx._manager.home_path):
        allowed = scope(ctx)
        if allowed is None:
            return
        tick = Tick(ctx, Store(db.path), time.time())
        if questions.quiet(tick, tick.now):
            return
        for route in allowed.routes:
            target = _target(ctx, host, profile, route)
            if target is None:
                continue
            owner, adapter, _ = target
            for item in await asyncio.to_thread(db.notices, owner, time.time()):
                if await _deliver_item(tick, host, db, item, adapter):
                    return


def _finished(future: Future[None]) -> None:
    if not future.cancelled() and future.exception() is not None:
        log.warning('Heartbeat notice dispatcher did not finish')


def schedule(ctx, host, profile: str, db: Ledger) -> None:
    from agent.async_utils import safe_schedule_threadsafe

    loop = getattr(host[0], '_gateway_loop', None)
    if loop is not None and loop.is_running() and db.path.is_file():
        future = safe_schedule_threadsafe(deliver_pending(ctx, host, profile, db), loop)
        if future is not None:
            future.add_done_callback(_finished)
