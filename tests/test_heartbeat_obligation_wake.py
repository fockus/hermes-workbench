"""No-network contracts for the obligation wake and evidence consumer."""

# pyright: reportMissingImports=false

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SOURCES = Path(__file__).resolve().parents[1] / "plugin-pack/sources"


class Wake(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [*sys.path, str(SOURCES)]))
        from heartbeat import obligation_wake as wake
        from heartbeat.obligation_evidence import Criterion
        from heartbeat.obligation_store import Ledger, Owner

        self.wake = wake
        self.sent, self.notices, self.reviews = [], [], []
        self.ledger = Ledger(Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))) / "heartbeat.db")
        self.owner = Owner("default", "route", "session", "42")
        self.item = self.ledger.register(owner=self.owner, source="message", slot="test", now=100,
                                         criteria=(Criterion("review", "answer the question"),))
        self.owner_live = True
        self.busy = False
        self.verdict = "incomplete"

    def saved(self, key):
        item = self.ledger.get(key)
        assert item is not None
        return item

    def cycle(self, now):
        def evaluate(item):
            self.reviews.append(item.id)
            return self.verdict, ()

        self.ledger.mark_due(now)
        self.wake.run_due(self.ledger, self.owner.profile, now, current=lambda item: self.owner_live,
                          busy=lambda item: self.busy, evaluate=evaluate,
                          inject=lambda item, text: self.sent.append((item, text)) or True, marked=True)
        self.notices.extend(item.id for item in self.wake.notices(self.ledger, now))

    def start(self, owner, text, now):
        return self.wake.start(self.ledger, owner, text, now, current=lambda item: self.owner_live and not self.busy)

    def test_followup_starts_only_after_exact_receipt_and_is_not_replayed(self):
        self.cycle(self.item.due - 1)
        self.assertEqual(self.sent, [])
        self.cycle(self.item.due)
        self.cycle(self.item.due)
        [(item, text)] = self.sent
        self.assertEqual(item.owner, self.owner)
        self.assertEqual(self.saved(item.id).attempts, 0)
        self.assertFalse(self.start(replace(self.owner, session="new"), text, item.due - 1))
        self.assertTrue(self.start(self.owner, text, item.due - 1))
        self.assertFalse(self.start(self.owner, text, item.due - 1))
        self.assertEqual(self.saved(item.id).attempts, 1)

    def test_busy_or_replaced_owner_receives_no_wake(self):
        self.busy = True
        self.cycle(self.item.due)
        self.assertEqual(self.reviews, [])
        self.busy, self.owner_live = False, False
        self.cycle(self.item.due)
        self.cycle(self.item.due)
        self.cycle(self.item.due)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.notices, [self.item.id])

    def test_ambiguous_model_result_does_not_authorize_followup_or_repeated_inference(self):
        self.verdict = "unknown"
        for delta in range(9):
            self.cycle(self.item.due + delta)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.reviews, [self.item.id])
        self.assertEqual(self.notices, [self.item.id])

    def test_missing_turn_start_is_not_replayed(self):
        self.cycle(self.item.due)
        [(item, text)] = self.sent
        self.assertFalse(self.start(self.owner, text, item.due))
        for delta in range(9):
            self.cycle(item.due + delta)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.notices, [item.id])

    def test_three_started_followups_exhaust_budget(self):
        for _ in range(3):
            item = self.saved(self.item.id)
            self.cycle(item.due)
            reserved, text = self.sent[-1]
            self.assertTrue(self.start(self.owner, text, reserved.due - 1))
        item = self.saved(self.item.id)
        self.cycle(item.due)
        self.cycle(item.due)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.notices, [item.id])

    def test_code_result_disarms_and_never_uses_reviewer(self):
        from heartbeat import obligation_review as review
        from heartbeat.obligation_evidence import Criterion
        from heartbeat.obligations import Scope

        item = self.ledger.register(owner=self.owner, source="next", slot="message", now=0,
                                    criteria=(Criterion("delivery", "same-session-result"),))
        rows = [{"id": 1, "role": "user", "content": "Send a saved answer"},
                {"id": 2, "role": "assistant", "content": f"[obligation result {item.id}]\nanswer"}]
        with patch.object(review, "_rows", return_value=rows), patch.object(review, "_invoke") as invoke:
            verdict, refs = review.evaluate(None, Scope({}, frozenset(), False), item)
        self.assertEqual((verdict, refs), ("done", ("message:2",)))
        invoke.assert_not_called()

    def test_checker_needs_saved_deliverable_and_explicit_excerpt_consent(self):
        from heartbeat import obligation_review as review
        from heartbeat.obligations import Scope

        rows = [{"id": 1, "role": "user", "content": "Please send the answer."},
                {"id": 2, "role": "assistant", "content": "Done."}]
        ctx = SimpleNamespace(redact_text=lambda text, **_: text)
        off = Scope({self.owner.route: frozenset({self.owner.actor})}, frozenset(), False)
        on = replace(off, share_excerpt=True)
        with (patch.object(review, "_rows", return_value=rows), patch.object(review, "scope", return_value=on),
              patch.object(review, "_invoke", return_value='{"verdict":"done","refs":[1,2]}') as invoke):
            self.assertEqual(review.evaluate(ctx, off, self.item), ("unknown", ()))
            invoke.assert_not_called()
            self.assertEqual(review.evaluate(ctx, on, self.item), ("unknown", ()))
            rows[1]["content"] = f"[obligation result {self.item.id}]\nThe answer is six."
            self.assertEqual(review.evaluate(ctx, on, self.item), ("done", ("message:1", "message:2")))

    def test_reserved_card_must_match_the_evaluated_assignee_state_and_board(self):
        from heartbeat import obligation_review as review
        from heartbeat.obligation_evidence import Criterion
        from heartbeat.obligations import Scope

        item = replace(self.item, board="board", task="card", board_identity="1:2",
                       criteria=(Criterion("check", "kanban-pr", "a" * 40),))
        card = {"id": item.task, "session_id": item.owner.session, "status": "ready", "claim_lock": None,
                "worker_pid": None, "assignee": "fixture", "current_run_id": None,
                "current_step_key": None, "completion_contract": None}
        allowed = Scope({}, frozenset({item.board}), False)
        with (patch.object(review, "_rows", return_value=[]),
              patch.object(review, "card_snapshot", return_value=("1:2", SimpleNamespace(**card), [])) as lookup):
            verdict, refs = review.evaluate(None, allowed, item, now=item.due)
            self.assertEqual(verdict, "incomplete")
            reserved = replace(item, evidence=refs, state="reserved")
            self.assertTrue(review.card_current(reserved))
            for change in ({"status": "done"}, {"status": "review"}, {"status": "blocked"},
                           {"assignee": "another"}, {"claim_lock": "new-claim"}):
                with self.subTest(change=change):
                    lookup.return_value = ("1:2", SimpleNamespace(**(card | change)), [])
                    self.assertFalse(review.card_current(reserved))
            lookup.return_value = None
            self.assertFalse(review.card_current(reserved))
            attachment = SimpleNamespace(id=1, kind="attached", created_at=item.due - 1)
            lookup.return_value = ("1:2", SimpleNamespace(**card), [attachment])
            self.assertFalse(review.card_current(reserved))
            self.assertEqual(review.evaluate(None, allowed, item, now=item.due), ("defer", ()))
            self.assertEqual(review.evaluate(None, allowed, item, now=item.due + 1800)[0], "incomplete")

    def test_reads_failures_and_noop_mutations_are_not_progress(self):
        from heartbeat.obligations import _verified_mutation

        for name, status, result in (("read_file", "ok", {"verified": True}),
                                     ("write_file", "ok", {"bytes_written": 1}),
                                     ("write_file", "error", {"verified": True}),
                                     ("write_file", "ok", {"verified": True, "error": "failed"}),
                                     ("patch", "ok", {"success": True, "no_change": True, "files_modified": ["x"]})):
            with self.subTest(name=name, status=status, result=result):
                self.assertFalse(_verified_mutation(name, status, result))
        self.assertTrue(_verified_mutation("patch", "ok", {"success": True, "files_modified": ["x"]}))

    def test_model_cannot_cite_missing_result_or_choose_recipient(self):
        from heartbeat import obligation_review as review

        rows = [{"id": 1, "role": "user", "content": "Please send the answer."},
                {"id": 2, "role": "assistant", "content": "The answer is six."}]
        ctx = SimpleNamespace(redact_text=lambda text, **_: text)
        for data in ({"verdict": "done", "refs": [1, 999]}, {"verdict": "done", "refs": [1]},
                     {"verdict": "done", "refs": [1, 2], "route": "different"}):
            with patch.object(review, "_invoke", return_value=json.dumps(data)):
                self.assertEqual(review._judge(ctx, self.item, rows), ("unknown", ()))
