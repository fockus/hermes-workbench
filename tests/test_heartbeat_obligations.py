"""Obligation ledger and evidence contracts, without a gateway or provider."""

# pyright: reportMissingImports=false

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SOURCES = Path(__file__).resolve().parents[1] / "plugin-pack/sources"


class Obligations(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [*sys.path, str(SOURCES)]))
        from heartbeat.obligation_evidence import Criterion, Evidence, decide
        from heartbeat.obligation_store import Ledger, Owner

        self.Ledger, self.Criterion, self.Evidence, self.decide = Ledger, Criterion, Evidence, decide
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))) / "heartbeat.db"
        self.ledger = Ledger(self.path)
        self.owner = Owner("default", "route", "session", "42")
        self.criteria = (Criterion("check", "regression", "rev-1"), Criterion("review", "explain the result"))

    def register(self, **kw):
        data = {"owner": self.owner, "source": "message-1", "slot": "fix", "criteria": self.criteria, "now": 100}
        return self.ledger.register(**(data | kw))

    def test_registration_replay_and_reopen_preserve_criteria_and_due_time(self):
        first = self.register()
        replay = self.register(now=300, criteria=(self.Criterion("review", "easier requirement"),))
        self.assertEqual(first, replay)
        reopened = self.Ledger(self.path)
        self.assertEqual(reopened.due("default", first.due - 1), [])
        self.assertEqual(reopened.due("default", first.due), [first])
        self.assertEqual(first.criteria, self.criteria)

    def test_one_request_can_have_separate_promises_and_cross_profile_work_is_not_visible(self):
        first, second = self.register(), self.register(slot="report")
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.ledger.due("other", first.due), [])

    def test_linked_card_uses_the_same_record_for_repeat_registration(self):
        first = self.register(board="default", task="card-1")
        repeat = self.register(board="default", task="card-1", source="message-2", now=200)
        self.assertEqual(first, repeat)

    def test_linking_the_same_request_to_its_card_does_not_duplicate_the_promised_criteria(self):
        item = self.register()
        linked = self.register(board="default", task="card", board_identity="1:2",
                               criteria=(self.Criterion("review", "replacement criterion"),))
        self.assertEqual((linked.id, linked.criteria, linked.due), (item.id, item.criteria, item.due))
        self.assertEqual((linked.board, linked.task, linked.board_identity), ("default", "card", "1:2"))
        self.assertEqual(self.ledger.due(self.owner.profile, item.due), [linked])

    def test_identity_change_cannot_take_over_existing_card(self):
        from dataclasses import replace

        self.register(board="default", task="card-1")
        with self.assertRaises(ValueError):
            self.register(board="default", task="card-1", owner=replace(self.owner, actor="43"))

    def test_stale_evidence_and_unconfirmed_self_report_do_not_pass(self):
        item = self.register()
        check = self.Evidence("check", "regression", "rev-0", "record-1", True)
        self.assertEqual(self.decide(item.criteria, [check]), "unknown")
        self.assertEqual(self.decide(item.criteria, []), "unknown")

    def test_review_cannot_override_failed_code_or_ungranted_acceptance(self):
        check = self.Evidence("check", "regression", "rev-1", "record-1", False)
        verdict = self.Evidence("review", "explain the result", "", "message-2", True)
        self.assertEqual(self.decide(self.criteria, [check, verdict]), "incomplete")
        self.assertEqual(self.decide((self.Criterion("approval", "owner accepts"),), [verdict]), "waiting_human")

    def test_code_result_passes_without_model_and_all_required_evidence_can_close(self):
        check = self.Evidence("check", "regression", "rev-1", "record-1", True)
        verdict = self.Evidence("review", "explain the result", "", "message-2", True)
        self.assertEqual(self.decide(self.criteria[:1], [check]), "done")
        self.assertEqual(self.decide(self.criteria, [check, verdict]), "done")

    def test_two_consumers_cannot_reserve_the_same_followup_and_completion_prevents_replay(self):
        item = self.register()
        due, other = item.due, self.Ledger(self.path)
        reserved = self.ledger.transition(item, "reserved", due)
        assert reserved is not None
        self.assertIsNone(other.transition(item, "reserved", due))
        started = other.transition(reserved, "open", due, increment=True)
        assert started is not None
        self.assertEqual(started.attempts, 1)
        self.assertGreater(started.due, due)
        self.assertIsNotNone(self.ledger.transition(started, "done", due))
        self.assertEqual(other.due("default", started.due), [])

    def test_progress_invalidates_old_due_snapshot_and_does_not_move_other_sources(self):
        first = self.register()
        other = self.register(source="message-2")
        now = first.due + 10
        self.ledger.mark_due(now)
        self.ledger.record_progress(self.owner, now, source=first.source)
        self.assertIsNone(self.ledger.transition(first, "checking", now))
        reopened = self.Ledger(self.path)
        self.assertEqual(reopened.due("default", now, marked=True), [other])
        saved = reopened.get(first.id)
        assert saved is not None
        self.assertEqual((saved.criteria, saved.due), (self.criteria, now + 1800))
        self.ledger.record_progress(self.owner, now - 1, source=first.source)
        self.assertEqual(reopened.get(first.id), saved)

    def test_ambiguous_source_progress_is_not_assigned_to_multiple_slots(self):
        first, second = self.register(), self.register(slot="second")
        self.ledger.record_progress(self.owner, first.due, source=first.source)
        self.assertEqual(self.ledger.due("default", first.due), sorted([first, second], key=lambda item: item.id))

    def test_stop_does_not_initialize_an_unused_obligation_store(self):
        self.ledger.cancel_session(self.owner.profile, self.owner.route, self.owner.session)
        self.assertFalse(self.path.exists())
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE original (data TEXT)")
        self.ledger.cancel_session(self.owner.profile, self.owner.route, self.owner.session)
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall(), [("original",)])

    def test_waiting_human_never_enters_eligible_queue(self):
        item = self.register()
        self.ledger.transition(item, "waiting_human", item.due)
        self.assertEqual(self.ledger.due("default", item.due * 10), [])

    def test_migration_preserves_existing_heartbeat_table(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE original (data TEXT)")
            conn.execute("INSERT INTO original VALUES ('preserved')")
        self.register()
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT data FROM original").fetchall(), [("preserved",)])
