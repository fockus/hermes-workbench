"""Heartbeat integration tests on the isolated stock Hermes host (HERMES_HOST_CONTRACT=1)."""

# pyright: reportMissingImports=false

import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

START = 1_767_268_800


@unittest.skipUnless(os.environ.get("HERMES_HOST_CONTRACT") == "1", "requires explicit stock Hermes host")
class HeartbeatSilence(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        home = scratch / "home"
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "HERMES_HOME": str(home / ".hermes"),
            "HERMES_KANBAN_HOME": str(scratch / "kanban"),
            "HERMES_INSTALL_STATE_DIR": str(scratch / "install-state"),
            "HERMES_DISABLE_LAZY_INSTALLS": "1", "PATH": os.defpath,
        }, clear=True))
        import hermes_bootstrap  # noqa: F401
        from heartbeat import tick
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        self.ctx = SimpleNamespace(get_config=lambda key: {"start": "00:00", "end": "00:01"}
                                   if key == "quiet_hours" else None, redact_text=lambda text, **_: text)
        self.tick, self.kb, self.board = tick, kb, kb.DEFAULT_BOARD
        self.conn = self.enterContext(closing(kbc.connect(board=self.board)))

    def claim(self, *, minutes=120, title="Fixture only"):
        with patch("time.time", return_value=START):
            task = self.kb.create_task(self.conn, board=self.board, title=title, assignee="ultracode-fixture")
            return self.kb.claim_task(self.conn, task, ttl_seconds=minutes * 60, claimer=self.kb._host_prefix() + "test")

    def run_tick(self, minutes):
        with patch("time.time", return_value=START + minutes * 60):
            return self.tick.run(self.ctx)

    def test_silence_without_proven_binding_preserves_live_claim(self):
        from heartbeat import detect, probe
        from heartbeat.store import Store

        original = self.claim(title="Untrusted card contents")
        store = Store(self.tick.state_dir() / "heartbeat.db")
        snapshot = self.tick.Tick(self.ctx, store, START + 31 * 60, probe.check().disabled)
        self.assertEqual([f.kind for f in detect.scan(self.conn, self.board, snapshot)], ["no_progress"])
        self.assertEqual(self.run_tick(29), [])

        notification = self.run_tick(31)

        task = self.kb.get_task(self.conn, original.id)
        self.assertEqual((task.status, task.block_kind, task.current_run_id, task.claim_lock),
                         ("running", None, original.current_run_id, original.claim_lock))
        self.assertEqual([e.kind for e in self.kb.list_events(self.conn, task.id)], ["created", "claimed"])
        self.assertEqual(store.actions_since(self.board, task.id), 0)
        self.assertEqual(len(notification), 1)
        self.assertIn(task.id, notification[0])
        self.assertNotIn("Untrusted card contents", notification[0])
        self.assertNotIn("/kanban-ask", notification[0])
        self.assertEqual(self.run_tick(41), [])

    def owned(self, backend="claude-code", *, card=None, route="exact-owner"):
        from harnessrunner.ownership import process_start
        from harnessrunner.store import SessionStore
        from heartbeat import escalation
        from heartbeat.store import Store
        from hermes_cli.kanban_db_dispatch import _process_fingerprint

        pid = os.getpid()
        worker = {}
        if card:
            # Some cases explicitly reclaim the run; point stock termination at a disposable child.
            child = self.enterContext(subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.buffer.read()"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ))
            pid = child.pid
            fingerprint = _process_fingerprint(pid)
            assert fingerprint
            with self.conn:
                self.conn.execute("UPDATE tasks SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                                  (pid, fingerprint, card.id))
                self.conn.execute("UPDATE task_runs SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                                  (pid, fingerprint, card.current_run_id))
            worker = {"worker_pid": pid, "worker_fingerprint": fingerprint}
        path = self.tick.state_dir() / "heartbeat.db"
        binding = escalation.Binding(
            attempt="attempt-1", backend=backend, worker="step-1", worker_session="backend-session",
            profile="default", route=route, owner_session="owner-session",
            board=self.board if card else "", task=card.id if card else "",
            run=card.current_run_id if card else None, claim=card.claim_lock if card else "",
            board_db=str(self.kb.kanban_db_path(board=self.board).resolve()) if card else "",
            board_identity=(f"{self.kb.kanban_db_path(board=self.board).stat().st_dev}:"
                            f"{self.kb.kanban_db_path(board=self.board).stat().st_ino}") if card else "",
            **worker,
        )
        SessionStore().save(binding.worker, heartbeat_attempt=binding.attempt, state="running",
                            session_id=binding.worker_session, harness=binding.backend,
                            pgid=pid, started=process_start(pid))
        escalation.started(Store(path), binding, START)
        return path, binding

    def serve(self, path, *, minutes, routes=None, pending=False, profile="default", send=None, probe_worker=None):
        from heartbeat import delivery, messengers
        from heartbeat.store import Store

        routes = {"exact-owner": "owner-session"} if routes is None else routes
        delivery.consume(Store(path), profile=profile, now=START + minutes * 60, owner_of=routes.get,
                         pending=lambda _: pending, inject=send or (lambda **_: True),
                         probe_worker=probe_worker or (lambda _: False), current=messengers.harness_attempt_matches)

    def test_owned_claude_skips_worker_and_scheduled_wake_times_out_once(self):
        path, binding = self.owned()
        sent = []

        self.assertEqual(self.run_tick(31), [])
        for minute in (31, 32, 33):
            self.serve(path, minutes=minute, send=lambda **kw: sent.append(kw) or True,
                       probe_worker=lambda _: self.fail("Claude has no safe worker probe"))

        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["session_key"], binding.route)
        self.assertFalse(sent[0]["content"].startswith("/"))
        self.assertEqual(self.run_tick(50), [])
        notice, = self.run_tick(51)
        self.assertIn(binding.worker, notice)
        self.assertEqual(self.run_tick(61), [])

    def test_changed_card_run_never_wakes(self):
        card = self.claim()
        path, _ = self.owned(card=card)
        self.run_tick(31)
        self.kb.reclaim_task(self.conn, card.id)
        replacement = self.kb.claim_task(self.conn, card.id, ttl_seconds=7200)
        self.assertNotEqual(card.current_run_id, replacement.current_run_id)

        self.serve(path, minutes=32, send=lambda **_: self.fail("stale binding woke a route"))
        self.assertEqual(self.run_tick(33), [])

    def test_replaced_worker_in_either_stock_row_never_wakes_owner(self):
        from heartbeat import escalation
        from heartbeat.store import Store

        card = self.claim()
        path, binding = self.owned(card=card)
        self.assertEqual(self.run_tick(31), [])
        store = Store(path)
        item, = escalation.active(store)
        self.assertTrue(escalation.fresh(store, item, now=START + 31 * 60))
        for table, key in (("tasks", card.id), ("task_runs", card.current_run_id)):
            for field, before, wrong in (("worker_pid", binding.worker_pid, 0),
                                         ("worker_started_at", binding.worker_fingerprint, "replaced")):
                with self.subTest(table=table, field=field):
                    with self.conn:
                        self.conn.execute(f"UPDATE {table} SET {field} = ? WHERE id = ?", (wrong, key))
                    try:
                        sent = []
                        self.serve(path, minutes=32, send=lambda sink=sent, **kw: sink.append(kw) or True)
                        self.assertEqual(sent, [])
                    finally:
                        with self.conn:
                            self.conn.execute(f"UPDATE {table} SET {field} = ? WHERE id = ?", (before, key))

    def test_worker_replaced_after_wake_admission_never_starts_old_wake(self):
        from heartbeat import delivery

        path, binding = self.owned(card=self.claim())
        self.assertEqual(self.run_tick(31), [])
        sent = []
        self.serve(path, minutes=31, send=lambda **kw: sent.append(kw["content"]) or True)
        [text] = sent
        with self.conn:
            self.conn.execute("UPDATE task_runs SET worker_started_at = ? WHERE id = ?", ("replaced", binding.run))
        with patch("time.time", return_value=START + 32 * 60):
            self.assertFalse(delivery._mark_wake_started((binding.profile, binding.route, binding.owner_session), text))

    def test_expired_task_or_run_claim_and_replaced_run_token_never_wake(self):
        card = self.claim()
        path, _ = self.owned(card=card)
        self.assertEqual(self.run_tick(31), [])

        for table, field, key, wrong in (
            ("tasks", "claim_expires", card.id, START + 31 * 60),
            ("task_runs", "claim_expires", card.current_run_id, START + 31 * 60),
            ("task_runs", "claim_lock", card.current_run_id, "replacement"),
        ):
            with self.subTest(table=table, field=field):
                original = self.conn.execute(f"SELECT {field} FROM {table} WHERE id = ?", (key,)).fetchone()[0]
                try:
                    with self.conn:
                        self.conn.execute(f"UPDATE {table} SET {field} = ? WHERE id = ?", (wrong, key))
                    sent = []
                    self.serve(path, minutes=32, send=lambda sink=sent, **kw: sink.append(kw) or True)
                    self.assertEqual(sent, [], "lost lease woke the owner")
                finally:
                    with self.conn:
                        self.conn.execute(f"UPDATE {table} SET {field} = ? WHERE id = ?", (original, key))

    def test_claim_expires_after_wake_admission_but_before_turn_start(self):
        from heartbeat import delivery, escalation
        from heartbeat.store import Store

        card = self.claim(minutes=33)
        path, binding = self.owned(card=card)
        self.assertEqual(self.run_tick(31), [])
        sent = []
        self.serve(path, minutes=32, send=lambda **kw: sent.append(kw["content"]) or True)
        [text] = sent
        with patch("time.time", return_value=START + 33 * 60):
            self.assertFalse(delivery._mark_wake_started((binding.profile, binding.route, binding.owner_session), text))
        [item] = escalation.active(Store(path))
        self.assertEqual(item.phase, "scheduled")
        self.assertEqual(self.run_tick(33), [])
        self.assertEqual(escalation.active(Store(path)), [])

    def test_card_progress_cancels_pending_wake_for_same_claim(self):
        from heartbeat import escalation
        from heartbeat.store import Store

        card = self.claim()
        path, binding = self.owned(card=card)
        self.run_tick(31)
        with patch("time.time", return_value=START + 32 * 60):
            self.kb.add_comment(self.conn, card.id, "worker", "completed a real progress milestone")

        sent = []
        self.serve(path, minutes=33, send=lambda **kw: sent.append(kw) or True)
        self.assertEqual(sent, [], "progress did not cancel pending wake")
        self.assertEqual(self.run_tick(33), [])
        [item] = escalation.active(Store(path))
        self.assertEqual((item.binding, item.phase, item.last_progress), (binding, "watch", START + 32 * 60))

    def test_approval_and_wrong_profile_do_not_admit_wake(self):
        path, _ = self.owned()
        self.run_tick(31)
        never = lambda **_: self.fail("unauthorized wake")
        self.serve(path, minutes=31, pending=True, send=never)
        self.serve(path, minutes=32, profile="another", send=never)
        sent = []
        self.serve(path, minutes=33, send=lambda **kw: sent.append(kw) or True)
        self.assertEqual(len(sent), 1)

    def test_pi_status_receipt_does_not_count_as_progress(self):
        path, binding = self.owned(backend="pi")
        sent, probed = [], []
        self.run_tick(31)
        self.serve(path, minutes=31, probe_worker=lambda run: probed.append(run.attempt) or True,
                   send=lambda **_: self.fail("status request still has its window"))
        self.assertEqual(self.run_tick(50), [])
        self.serve(path, minutes=50, send=lambda **_: self.fail("wake too early"))
        self.run_tick(51)
        self.serve(path, minutes=51, send=lambda **kw: sent.append(kw) or True)
        self.assertEqual(probed, [binding.attempt])
        self.assertEqual(len(sent), 1)

    def test_ambiguous_wake_is_not_replayed_after_a_restart(self):
        path, _ = self.owned()
        self.run_tick(31)

        def interrupted(**_):
            raise OSError("after sending")

        self.serve(path, minutes=31, send=interrupted)
        self.serve(path, minutes=32, send=lambda **_: self.fail("ambiguous wake replayed"))
        notice, = self.run_tick(51)
        self.assertIn("no confirmed orchestrator recovery", notice)
        self.assertEqual(self.run_tick(61), [])

    def test_stale_process_receipt_never_wakes_even_if_record_still_says_running(self):
        from harnessrunner.store import SessionStore

        path, binding = self.owned()
        self.run_tick(31)
        SessionStore().save(binding.worker, started="different process fingerprint")
        sent = []
        self.serve(path, minutes=31, send=lambda **kw: sent.append(kw) or True)
        self.assertEqual(sent, [])
        notice, = self.run_tick(32)
        self.assertIn("backend start receipt no longer verifiable", notice)
        self.assertEqual(self.run_tick(42), [])

    def test_rebound_route_notifies_without_delivering(self):
        path, _ = self.owned()
        self.run_tick(31)
        self.serve(path, minutes=31, routes={"exact-owner": "another-session"},
                   send=lambda **_: self.fail("a new owner received the old wake"))
        notice, = self.run_tick(32)
        self.assertIn("orchestrator route unavailable", notice)
        self.assertEqual(self.run_tick(42), [])

    def test_harness_binding_comes_from_pid_and_session_publication(self):
        from harnessrunner.store import SessionStore
        from heartbeat import escalation, messengers
        from heartbeat.store import Store

        path = self.tick.state_dir() / "heartbeat.db"
        session_store, store = SessionStore(), Store(path)
        step = SimpleNamespace(task_id="harness-step", harness="claude-code")
        tracker = messengers.HarnessTracker(session_store, store, step, ("default", "exact-owner", "owner-session"))
        clock = START
        with patch("time.time", side_effect=lambda: clock):
            tracker.save(step.task_id, state="running", session_id="predicted-only")
            self.assertEqual(escalation.active(store), [])
            tracker.save(step.task_id, pgid=123, started="fingerprint", session_id="actual-session")
            [item] = escalation.active(store)
            self.assertEqual(item.binding.worker_session, "actual-session")
            record = session_store.load(step.task_id)
            assert record is not None
            self.assertEqual(item.binding.attempt, record["heartbeat_attempt"])
            clock = START + 11 * 60
            tracker.observe(SimpleNamespace(kind="progress", raw={"type": "rate_limit_event"}))
            self.assertEqual(escalation.active(store)[0].last_progress, START)
            tracker.observe(SimpleNamespace(kind="progress", raw={"type": "assistant"}))
            self.assertEqual(escalation.active(store)[0].last_progress, clock)
            tracker.finished()
            self.assertEqual(escalation.active(store), [])

    def manager(self, *, session="owner-session", route="exact-owner"):
        entry = SimpleNamespace(session_key=route, session_id=session)
        runner = SimpleNamespace(_running=True, _served_profile_for_home=lambda _: "default",
                                 session_store=SimpleNamespace(lookup_by_session_key={route: entry}.get))
        return SimpleNamespace(_gateway_message_injector=(runner, None), _cli_ref=None,
                               has_tui_message_injector=False, home_path=Path(os.environ["HERMES_HOME"]))

    def test_harness_registration_requires_exact_bound_gateway_owner(self):
        from agent.subagent_lifecycle import bind_subagent_parent
        from gateway.session_context import clear_session_vars, set_session_vars
        from heartbeat.delivery import harness_tracker

        manager = self.manager()
        step = SimpleNamespace(harness="claude-code")
        parent = SimpleNamespace(session_id="owner-session", _delegate_depth=0)
        with bind_subagent_parent(parent):
            tokens = set_session_vars(session_key="neighbor", session_id=parent.session_id, profile="default")
            self.addCleanup(clear_session_vars, tokens)
            self.assertIsNone(harness_tracker(manager, None, step))
            tokens = set_session_vars(session_key="exact-owner", session_id=parent.session_id, profile="default")
            self.addCleanup(clear_session_vars, tokens)
            tracker = harness_tracker(manager, None, step)
            assert tracker is not None
            self.assertEqual(tracker.owner, ("default", "exact-owner", "owner-session"))

    def test_hermes_child_is_bound_at_its_turn_not_to_its_own_route(self):
        from agent.subagent_lifecycle import bind_subagent_parent
        from gateway.session_context import clear_session_vars, set_session_vars
        from heartbeat import escalation
        from heartbeat.delivery import child_event
        from heartbeat.store import Store

        ctx = SimpleNamespace(_manager=self.manager())
        child = SimpleNamespace(session_id="child-session", _subagent_id="Hermes-worker",
                                _parent_session_id="owner-session", _current_turn_id="turn-1")
        path = self.tick.state_dir() / "heartbeat.db"
        tokens = set_session_vars(session_key="exact-owner", session_id="owner-session", profile="default")
        self.addCleanup(clear_session_vars, tokens)
        with bind_subagent_parent(child), patch("time.time", return_value=START):
            child_event(ctx, "start", session_id=child.session_id, turn_id=child._current_turn_id)
        item, = escalation.active(Store(path))
        self.assertEqual((item.binding.route, item.binding.worker, item.binding.worker_session),
                         ("exact-owner", "Hermes-worker", "child-session"))
        with bind_subagent_parent(child), patch("time.time", return_value=START + 31 * 60):
            child_event(ctx, "finish", session_id=child.session_id, turn_id=child._current_turn_id)
        self.assertEqual(self.run_tick(32), [])

    def test_overlapping_consumers_make_one_wake_attempt(self):
        path, _ = self.owned()
        self.run_tick(31)
        sent = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.serve, path, minutes=31, send=lambda **kw: sent.append(kw) or True)
                       for _ in range(2)]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual(len(sent), 1)

    def test_watchdog_comment_does_not_restart_the_silence_clock(self):
        task = self.claim()
        with patch("time.time", return_value=START + 29 * 60):
            self.kb.add_comment(self.conn, task.id, "heartbeat", "previous diagnostic")
        lines = self.run_tick(31)
        self.assertEqual(len(lines), 1)
        self.assertIn(task.id, lines[0])

    def test_only_a_trusted_wake_turn_records_started_and_gets_a_new_window(self):
        from gateway.session_context import clear_session_vars, set_session_vars
        from heartbeat import escalation
        from heartbeat.delivery import child_event
        from heartbeat.store import Store

        path, binding = self.owned()
        self.run_tick(31)
        sent = []
        self.serve(path, minutes=31, send=lambda **kw: sent.append(kw["content"]) or True)
        # Delivery also answers open questions; obligations are off here, so the plugin reads no config.
        ctx = SimpleNamespace(_manager=self.manager(), plugin_id="heartbeat", get_config=lambda key: None)
        store = Store(path)
        event = SimpleNamespace(text=sent[0], internal=False, message_id='["plugin","heartbeat","exact-owner","id"]')
        tokens = set_session_vars(session_key=binding.route, session_id=binding.owner_session,
                                  profile=binding.profile, turn_event=event)
        self.addCleanup(clear_session_vars, tokens)
        with patch("time.time", return_value=START + 40 * 60):
            child_event(ctx, "start", session_id=binding.owner_session)
            self.assertEqual(escalation.active(store)[0].phase, "scheduled")
            event.internal = True
            child_event(ctx, "start", session_id=binding.owner_session)
        self.assertEqual(escalation.active(store)[0].phase, "started")
        self.assertEqual(self.run_tick(51), [])
        self.assertEqual(len(self.run_tick(60)), 1)

    def test_existing_needs_input_remains_answerable(self):
        from heartbeat import command

        task = self.claim()
        self.kb.reclaim_task(self.conn, task.id)
        self.assertTrue(self.kb.block_task(self.conn, task.id, kind="needs_input", reason="owner asked"))
        [line] = self.run_tick(1)
        qid = line.rsplit("/kanban-ask ", 1)[1]
        self.assertIn("answered", command.handle(self.ctx, f"{qid} answer proceed"))
        self.assertEqual(self.kb.get_task(self.conn, task.id).status, "ready")

    def test_queued_fallback_for_finished_run_is_not_printed(self):
        from heartbeat import questions

        task = self.claim()
        with patch.object(questions, "quiet", return_value=True):
            self.assertEqual(self.run_tick(31), [])
        self.kb.reclaim_task(self.conn, task.id)
        self.assertEqual(self.run_tick(32), [])

    def test_new_card_activity_cancels_pending_fallback_and_allows_later_incident(self):
        from heartbeat import questions

        task = self.claim()
        with patch.object(questions, "quiet", return_value=True):
            self.assertEqual(self.run_tick(31), [])
        with patch("time.time", return_value=START + 32 * 60):
            self.kb.add_comment(self.conn, task.id, "worker", "completed a step")
        self.assertEqual(self.run_tick(33), [])
        self.assertEqual(len(self.run_tick(63)), 1)
        self.assertEqual(self.run_tick(73), [])

    def test_silence_does_not_suppress_independent_expired_claim(self):
        task = self.claim(minutes=5)

        self.run_tick(31)

        self.assertEqual(self.kb.get_task(self.conn, task.id).status, "ready")
        self.assertIn("reclaimed", [event.kind for event in self.kb.list_events(self.conn, task.id)])
