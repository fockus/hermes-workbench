"""Exact-owner checks at async Kanban launch boundaries, using an offline stock gateway."""

# pyright: reportMissingImports=false

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import test_kanban_heartbeat_fence as fence
import test_kanban_heartbeat_gateway_lifecycle as gateway


class KanbanFenceReceipt(fence.KanbanFence):
    async def test_binding_fields_include_the_stock_worker_identity(self):
        grant = self.grant()
        grant.begin(self.step(grant))
        grant.publish(os.getpid())

        fields = grant.binding_fields()

        row = self.conn.execute("SELECT worker_pid, worker_started_at FROM task_runs WHERE id = ?",
                                (grant.run,)).fetchone()
        self.assertEqual((fields.get("worker_pid"), fields.get("worker_fingerprint")), tuple(row))


class KanbanOwnerRace(gateway.KanbanGatewayLifecycle):
    def setup_race(self):
        from harnessrunner import live

        self.backend()
        self.addAsyncCleanup(self.release_backend)
        self.enterContext(patch("harnessrunner.prepare.guard.git_floor", return_value=None))
        self.spawn = self.enterContext(patch.object(live, "Run", wraps=live.Run))

    def rotate(self):
        # Rotate the authoritative route without the /new command's independent stock stop.
        successor = self.runner.session_store.reset_session(self.scope.route)
        assert successor is not None
        self.assertNotEqual(successor.session_id, self.owner)

    def receipts_count(self):
        if not self.receipts.is_file():
            return 0
        with closing(sqlite3.connect(self.receipts)) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'tracked_runs'").fetchone():
                return 0
            return conn.execute("SELECT count(*) FROM tracked_runs").fetchone()[0]

    async def dispatch_and_finish(self):
        with self.turn():
            handle = self.invoke()
            self.assertEqual(handle.get("status"), "dispatched", handle)
            # The RED path must not stall in a model turn if it sends the fixture prompt.
            (self.scratch / "release").touch()
            return await self.completed(handle)

    def assert_released(self, event, *, published):
        self.assertEqual(event["status"], "error")
        self.assertFalse((self.scratch / "received").exists())
        card = self.card()
        self.assertEqual((card.status, card.claim_lock, card.worker_pid), ("ready", None, None))
        events = [entry.kind for entry in self.kb.list_events(self.conn, self.task)]
        self.assertEqual(events.count("spawned"), int(published))
        self.assertEqual(self.conn.execute("SELECT worker_pid FROM task_runs WHERE task_id = ?",
                                           (self.task,)).fetchall()[0][0], None)

    async def test_exact_route_rotates_while_queued_and_worker_never_prepares(self):
        from harnessrunner import runner
        from tools import async_delegation as ad

        self.setup_race()
        gate = threading.Event()
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        self.addCleanup(gate.set)
        pool.submit(gate.wait)
        with patch.object(ad, "_get_executor", return_value=pool), \
                patch.object(runner, "prepare", wraps=runner.prepare) as prepare:
            try:
                with self.turn():
                    handle = self.invoke()
                    self.assertEqual(handle.get("status"), "dispatched", handle)
                    self.rotate()
                    gate.set()
                    event = await self.completed(handle)
            finally:
                gate.set()
        prepare.assert_not_called()
        self.spawn.assert_not_called()
        self.assertEqual(self.receipts_count(), 0)
        self.assert_released(event, published=False)

    async def test_exact_route_rotates_at_spawn_boundary_and_no_process_starts(self):
        from harnessrunner.kanban import KanbanGrant

        self.setup_race()
        before_spawn = KanbanGrant.before_spawn
        rotated = False

        def rotate_after_fence(grant):
            nonlocal rotated
            before_spawn(grant)
            if not rotated:
                self.rotate()
                rotated = True

        with patch.object(KanbanGrant, "before_spawn", rotate_after_fence):
            event = await self.dispatch_and_finish()

        self.assertTrue(rotated)
        self.spawn.assert_not_called()
        self.assertEqual(self.receipts_count(), 0)
        self.assert_released(event, published=False)

    async def test_exact_route_rotates_during_spawn_and_child_is_reaped_without_receipt(self):
        from harnessrunner.process import Run

        self.setup_race()
        children = []

        def spawn_then_rotate(*args, **kwargs):
            child = Run(*args, **kwargs)
            children.append(child)
            self.rotate()
            return child

        self.spawn.side_effect = spawn_then_rotate
        event = await self.dispatch_and_finish()

        child, = children
        self.assertIsNotNone(child.proc.returncode)
        self.assertEqual(self.receipts_count(), 0)
        self.assert_released(event, published=False)

    async def test_exact_route_rotates_after_stock_publication_and_no_heartbeat_receipt_is_written(self):
        from harnessrunner.kanban import KanbanGrant

        self.setup_race()
        publish = KanbanGrant.publish

        def publish_then_rotate(grant, pid):
            publish(grant, pid)
            self.rotate()

        with patch.object(KanbanGrant, "publish", publish_then_rotate):
            event = await self.dispatch_and_finish()

        self.spawn.assert_called_once()
        self.assertEqual(self.receipts_count(), 0)
        self.assert_released(event, published=True)

    async def test_exact_route_rotates_before_first_stdin_and_no_prompt_is_sent(self):
        from harnessrunner.kanban import KanbanGrant

        self.setup_race()
        check_current = KanbanGrant.check_current
        rotated = False

        def check_then_rotate(grant):
            nonlocal rotated
            check_current(grant)
            if not rotated and self.receipts_count():
                self.rotate()
                rotated = True

        with patch.object(KanbanGrant, "check_current", check_then_rotate):
            event = await self.dispatch_and_finish()

        self.assertTrue(rotated)
        self.spawn.assert_called_once()
        with closing(sqlite3.connect(self.receipts)) as conn:
            self.assertEqual(conn.execute("SELECT phase FROM tracked_runs").fetchall(), [("resolved",)])
        self.assert_released(event, published=True)


def load_tests(loader, _suite, _pattern):
    return loader.suiteClass(case(name) for case in (KanbanFenceReceipt, KanbanOwnerRace) for name in case.__dict__
                             if name.startswith("test_"))
