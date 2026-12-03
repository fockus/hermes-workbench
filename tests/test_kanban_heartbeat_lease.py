"""Reserved manual lane, lease-only liveness, receipt migration and failure boundaries."""

# pyright: reportMissingImports=false

import asyncio
import dataclasses
import os
import sqlite3
import sys
import time
from unittest.mock import patch

from test_kanban_heartbeat_fence import KanbanFence


class KanbanLease(KanbanFence):
    async def test_stock_dispatch_expired_unspawned_claim_skips_manual_lane(self):
        from hermes_cli import kanban_db_dispatch as kbd

        grant = self.grant()
        predicate = kbd._profile_exists_fn()
        assert predicate is not None
        self.assertFalse(predicate(grant.assignee))
        with self.conn:
            self.conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (self.task,))
        calls = []
        result = kbd.dispatch_once(self.conn, board=self.board, spawn_fn=lambda *a, **k: calls.append(a))
        self.assertEqual(self.card().status, "ready")
        self.assertIn(self.task, result.skipped_nonspawnable)
        self.assertEqual(calls, [])

    async def test_lease_refresh_prevents_stock_silence_kill_without_progress(self):
        from harnessrunner.ownership import process_start
        from harnessrunner.store import SessionStore
        from heartbeat import escalation
        from heartbeat.store import Store
        from hermes_cli import kanban_db_dispatch as kbd

        grant = self.grant()
        step = self.step(grant)
        grant.begin(step)
        tracker = self.tracker(SessionStore(), step, grant)
        tracker.save(step.task_id, session_id="fixture-session", pgid=os.getpid(), started=process_start(os.getpid()))
        store = Store(self.scratch / "receipts.db")
        before, = escalation.active(store)
        with self.conn:
            self.conn.execute("UPDATE task_runs SET started_at = 1 WHERE id = ?", (grant.run,))
            self.conn.execute("UPDATE tasks SET last_heartbeat_at = 1 WHERE id = ?", (self.task,))
        events = len(self.kb.list_events(self.conn, self.task))
        grant.refresh()
        signalled = []
        result = kbd.detect_stale_running(self.conn, stale_timeout_seconds=1,
                                         signal_fn=lambda *args: signalled.append(args))
        self.assertEqual((result, signalled), ([], []))
        card = self.card()
        assert card.last_heartbeat_at is not None and card.claim_expires is not None
        self.assertGreaterEqual(card.last_heartbeat_at, int(time.time()) - 1)
        self.assertGreater(card.claim_expires, time.time())
        self.assertEqual(escalation.active(store)[0].last_progress, before.last_progress)
        self.assertEqual(len(self.kb.list_events(self.conn, self.task)), events)
        with self.conn:
            self.conn.execute("UPDATE tasks SET claim_lock = 'other' WHERE id = ?", (self.task,))
        with self.assertRaises(ValueError):
            grant.refresh()

    async def test_work_grant_rejects_replaced_prompt(self):
        grant = self.grant()
        with self.assertRaises(ValueError):
            grant.begin(dataclasses.replace(self.step(grant), prompt="caller supplied different work"))

    async def test_lost_claim_during_prepare_launches_nothing(self):
        from harnessrunner.runner import Runner

        grant = self.grant()
        step = self.step(grant)
        ready = self.prepared(step)

        def prepare(*_, **_kwargs):
            with self.conn:
                self.conn.execute("UPDATE tasks SET claim_lock = 'other' WHERE id = ?", (self.task,))
            return ready

        with patch("harnessrunner.runner.prepare", side_effect=prepare), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker):
            result = Runner().run_step(step, _kanban=grant)
        self.assertNotEqual(result.exit_status, 0)
        self.assertFalse((self.scratch / "launches").exists())
        self.assertFalse((self.scratch / "receipts.db").exists())

    async def test_receipt_write_failure_never_feeds_work_and_settles_only_ended_worker(self):
        from harnessrunner.runner import Runner

        grant = self.grant(backend="claude-code")
        step = self.step(grant)
        with patch("harnessrunner.runner.prepare", return_value=self.prepared(step)), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker), \
                patch("heartbeat.escalation.started", side_effect=sqlite3.OperationalError("fixture disk failure")):
            result = Runner().run_step(step, _kanban=grant)
        self.assertNotEqual(result.exit_status, 0)
        self.assertFalse((self.scratch / "received").exists())
        self.assertEqual(self.card().status, "ready")

    async def test_hard_deadline_survives_no_idle_policy_and_manual_lane_never_spawns(self):
        from harnessrunner.process import EXIT_TIMEOUT
        from harnessrunner.runner import Runner
        from hermes_cli import kanban_db_dispatch as kbd

        grant = self.grant(backend="claude-code")
        step = dataclasses.replace(self.step(grant), hard_timeout=1)
        ready = self.prepared(step)
        assert ready.env is not None
        ready.env["FIXTURE_DELAY"] = "10"
        with patch("harnessrunner.runner.prepare", return_value=ready), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker):
            result = Runner().run_step(step, _kanban=grant)
        self.assertEqual(result.exit_status, EXIT_TIMEOUT)
        spawns = []
        dispatched = kbd.dispatch_once(self.conn, board=self.board, spawn_fn=lambda *a, **k: spawns.append(a))
        self.assertEqual(spawns, [])
        self.assertIn(self.task, dispatched.skipped_nonspawnable)
        self.assertEqual(self.card().assignee, "harness:manual")

    async def test_exit_zero_is_not_a_card_completion(self):
        from harnessrunner.runner import Runner

        grant = self.grant(backend="claude-code")
        step = self.step(grant)
        ready = self.prepared(step)
        assert ready.env is not None
        ready.env["FIXTURE_SUCCESS"] = "1"
        with patch("harnessrunner.runner.prepare", return_value=ready), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker):
            result = Runner().run_step(step, _kanban=grant)
        self.assertEqual(result.exit_status, 0)
        card = self.card()
        self.assertEqual((card.status, card.assignee, card.current_run_id), ("ready", "harness:manual", None))
        self.assertNotIn("completed", [e.kind for e in self.kb.list_events(self.conn, self.task)])

    async def test_settlement_refuses_a_still_living_worker(self):
        grant = self.grant()
        grant.begin(self.step(grant))
        grant.publish(os.getpid())
        with self.assertRaises(ValueError):
            grant.settle(os.getpid(), 0)
        self.assertEqual(self.card().status, "running")

    async def test_stock_dispatch_crashed_verified_worker_never_spawns_manual_lane(self):
        from hermes_cli import kanban_db_dispatch as kbd

        grant = self.grant()
        grant.begin(self.step(grant))
        proc = await asyncio.create_subprocess_exec(sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.read()",
                                                    stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            grant.publish(proc.pid)
        finally:
            await asyncio.wait_for(proc.communicate(), timeout=5)
        with self.conn:
            self.conn.execute("UPDATE tasks SET started_at = 1 WHERE id = ?", (self.task,))
        calls = []
        result = kbd.dispatch_once(self.conn, board=self.board, spawn_fn=lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])
        self.assertIn(self.task, result.skipped_nonspawnable)
        self.assertEqual(self.card().status, "ready")

    async def test_spawn_failure_has_no_receipt_work_or_second_attempt(self):
        from harnessrunner.runner import Runner

        grant = self.grant()
        step = self.step(grant)
        ready = self.prepared(step)
        assert ready.plan is not None
        ready = dataclasses.replace(ready, plan=dataclasses.replace(ready.plan, binary="/nonexistent-fixture"))
        with patch("harnessrunner.runner.prepare", return_value=ready), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker):
            runner = Runner()
            result = runner.run_step(step, _kanban=grant)
        self.assertNotEqual(result.exit_status, 0)
        self.assertFalse((self.scratch / "receipts.db").exists())
        self.assertFalse((self.scratch / "received").exists())
        with self.assertRaises(ValueError):
            Runner().resume(step.task_id)
        with self.assertRaises(ValueError):
            Runner().run_step(step, _kanban=grant)

    async def test_live_silence_refreshes_lease_independently_of_backend_events(self):
        from harnessrunner import process
        from harnessrunner.runner import Runner

        grant = self.grant(backend="claude-code")
        step = self.step(grant)
        real_feed = process.Run.feed

        def feed(run, first):
            with self.conn:
                self.conn.execute("UPDATE tasks SET last_heartbeat_at = 1 WHERE id = ?", (self.task,))
            return real_feed(run, first)

        with patch("harnessrunner.runner.prepare", return_value=self.prepared(step)), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker), \
                patch.object(process.Run, "feed", feed), patch.object(process, "LEASE_TICK", 0.01):
            Runner().run_step(step, _kanban=grant)
        self.assertNotEqual(self.card().last_heartbeat_at, 1)
        self.assertNotIn("heartbeat", [event.kind for event in self.kb.list_events(self.conn, self.task)])

    async def test_ordinary_runner_keeps_queued_resume_behavior_without_grant(self):
        from harnessrunner.runner import Runner
        from heartbeat.messengers import HarnessTracker
        from heartbeat.store import Store

        grant = self.grant(backend="claude-code")
        step = dataclasses.replace(self.step(grant), idle_timeout=2)
        ready = self.prepared(step)
        assert ready.env is not None
        ready.env["FIXTURE_SUCCESS"] = "1"
        runner = Runner()

        def prepare(*_):
            runner.send(step.task_id, "ordinary queued follow-up", "queue")
            return ready

        def tracker(sessions, current):
            return HarnessTracker(sessions, Store(self.scratch / "receipts.db"), current, grant.owner)

        with patch("harnessrunner.runner.prepare", side_effect=prepare), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=tracker):
            result = runner.run_step(step)
        self.assertEqual(result.exit_status, 0)
        self.assertEqual(len((self.scratch / "launches").read_text().splitlines()), 2)
        self.assertNotIn("kanban_bound", runner.sessions.load(step.task_id) or {})
        self.assertEqual(self.card().status, "running")

    async def test_old_receipt_schema_rows_migrate_without_changing_offboard_binding(self):
        from heartbeat import escalation
        from heartbeat.store import Store

        path = self.scratch / "legacy.db"
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE tracked_runs (attempt TEXT PRIMARY KEY, backend TEXT, worker TEXT, "
                         "worker_session TEXT, profile TEXT, route TEXT, owner_session TEXT, board TEXT, task TEXT, "
                         "run INTEGER, claim TEXT, last_progress REAL, phase TEXT DEFAULT 'watch', changed REAL, "
                         "incident TEXT, reason TEXT DEFAULT '', version INTEGER DEFAULT 0)")
            conn.execute("INSERT INTO tracked_runs (attempt, backend, worker, worker_session, profile, route, "
                         "owner_session, board, task, run, claim, last_progress, changed) "
                         "VALUES ('legacy', 'pi', 'worker', 'sid', 'default', 'route', 'owner', '', '', NULL, '', 1, 1)")
        item, = escalation.active(Store(path))
        self.assertEqual((item.binding.attempt, item.binding.board_db), ("legacy", ""))
        self.assertTrue(escalation.fresh(Store(path), item))


def load_tests(loader, _suite, _pattern):
    return loader.suiteClass(KanbanLease(name) for name in KanbanLease.__dict__ if name.startswith("test_"))
