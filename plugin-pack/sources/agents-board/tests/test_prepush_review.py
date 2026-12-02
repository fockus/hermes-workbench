"""Pre-push review round: reproductions for the Astra findings fixed in this pass.

Each class reproduces one finding against the code as reviewed:

* ``DeliveryRangeReceiptTest`` (finding 1) — a replaced inbox of at least the staged end
  offset must not let an old turn receipt advance the cursor over new bytes;
* ``RotatedRouteTest`` (finding 2) — a post-compression child session id must be resolved
  through the native identity before writing, and an unresolvable route is an explicit error;
* ``BoundedStaleEventTest`` (finding 3) — one oversized existing entry must not block an
  unrelated write; the journal event is a fixed, bounded set of fields;
* ``CorruptInboxBudgetTest`` (finding 4) — a garbage inbox is scanned in bounded passes and
  resumes from a quarantine position, never from scratch under the inbox lock;
* ``StopFabricationTest`` (finding 9) — an unknown child id with an unreadable continuation
  row must not fabricate a second completed entry.
"""

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

try:  # package import under ``unittest discover`` from the plugin root
    from . import support
except ImportError:  # top-level import under ``discover -s tests``
    import support

plugin = support.load()
registry = plugin.registry
inbox_mod = plugin.inbox

AGED = "2026-01-01T00:00:00+00:00"


class DeliveryRangeReceiptTest(unittest.TestCase):
    """Finding 1: received() commits a precise byte range, not just a final offset."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)
        self.inbox = self.hooks.inbox

    def test_a_regrown_inbox_is_not_skipped_by_an_old_receipt(self):
        self.inbox.append("sess-b", "sess-a", "one")
        block = self.hooks.pre_llm_call(session_id="sess-b", turn_id="t1")["context"]
        old_size = self.inbox.path("sess-b").stat().st_size

        # Replace the file with a longer, different line: the old end offset now lies
        # inside new content. A receipt for the old bytes must not advance the cursor.
        replacement = ("2026-12-02T10:00:00+00:00 sess-a -> "
                       + "replacement message " * 20 + "\n")
        self.assertGreater(len(replacement.encode("utf-8")), old_size)
        self.inbox.path("sess-b").write_text(replacement, "utf-8")

        support.provider_receipt(self.hooks, "t1", block)
        self.assertFalse(self.inbox.pos_path("sess-b").exists(),
                         "an old receipt advanced the cursor over new bytes")

        again = self.hooks.pre_llm_call(session_id="sess-b", turn_id="t2")
        self.assertIsNotNone(again)
        self.assertIn("replacement message", again["context"])

    def test_an_appended_message_still_commits_and_the_new_one_stays(self):
        self.inbox.append("sess-b", "sess-a", "one")
        block = self.hooks.pre_llm_call(session_id="sess-b", turn_id="t1")["context"]
        self.inbox.append("sess-b", "sess-a", "two")
        support.provider_receipt(self.hooks, "t1", block)
        self.assertEqual([r["text"] for r in self.inbox.read("sess-b")[0]], ["two"])


class RotatedRouteTest(unittest.TestCase):
    """Finding 2: resolve the recipient by stable id AND current session id; say what was confirmed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.board = registry.Board(registry.default_root(self.home))
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)

    def seed_session_row(self, session_id, child_id, parent_id):
        with sqlite3.connect(self.home / "state.db") as db:
            db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, model_config TEXT)")
            db.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?)",
                       (session_id, json.dumps({"_subagent_id": child_id,
                                                "_delegate_from": parent_id})))

    def native(self, child):
        native = ModuleType("tools.delegate_tool_registry")
        native._active_subagents_lock = threading.Lock()
        native._active_subagents = {"sub-1": {"agent": child}}
        return mock.patch.dict(sys.modules, {"tools.delegate_tool_registry": native})

    def test_a_rotated_child_id_in_another_profile_is_refused_before_writing(self):
        self.hooks.subagent_start(**support.start_payload())
        self.seed_session_row("rotated", "sub-1", "sess-parent")
        child = SimpleNamespace(_subagent_id="sub-1", session_id="rotated",
                                _delegate_profile_home=self.home / "profiles" / "other")
        with self.native(child):
            result = json.loads(self.hooks.msg({"to": "rotated", "text": "a note"},
                                               session_id="sess-parent"))
            self.assertEqual(result.get("error"), "cross_profile_recipient")
            self.assertFalse(self.hooks.inbox.path("rotated").exists())

    def test_a_rotated_child_id_in_this_profile_is_a_confirmed_route(self):
        self.hooks.subagent_start(**support.start_payload())
        self.seed_session_row("rotated", "sub-1", "sess-parent")
        child = SimpleNamespace(_subagent_id="sub-1", session_id="rotated",
                                _delegate_profile_home=self.home)
        with self.native(child):
            result = json.loads(self.hooks.msg({"to": "rotated", "text": "a note"},
                                               session_id="sess-parent"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["to"], "rotated")
            self.assertEqual(result["route"], "confirmed")
            self.assertTrue(self.hooks.inbox.path("rotated").exists())

    def test_an_unknown_external_id_is_written_locally_and_says_so(self):
        result = json.loads(self.hooks.msg({"to": "ext-client", "text": "hello"},
                                           session_id="sess-parent"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["route"], "local_spool")
        self.assertTrue(self.hooks.inbox.path("ext-client").exists())


class BoundedStaleEventTest(unittest.TestCase):
    """Finding 3: a large existing entry cannot block the journal or another agent's write."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")

    def test_an_oversized_entry_still_flips_and_an_unrelated_write_succeeds(self):
        self.board.start(agent_id="huge", session_id="sess-huge", task="work")
        self.board.start_session("neighbour")
        data = json.loads(self.board.path.read_text("utf-8"))
        entry = data["agents"]["huge"]
        entry["task"] = "x" * 6000
        entry["summary"] = "y" * 6000
        entry["extra_field_from_a_foreign_writer"] = "z" * 20000
        entry["updated_at"] = AGED
        self.board.path.write_text(json.dumps(data), "utf-8")

        self.board.start_session("fresh")  # sweeps the huge entry, then commits
        self.assertIn("fresh", self.board.read()["agents"])

        events = [json.loads(line) for line in
                  (self.board.root / "events.jsonl").read_text("utf-8").splitlines() if line]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["agent_id"], "huge")
        self.assertEqual(set(events[0]), {"agent_id", "updated_at", "event"})
        self.assertLessEqual(len(json.dumps(events[0]).encode("utf-8")), 512)

        # The big-but-unrelated entry no longer blocks a second, independent write.
        self.board.touch_session("neighbour")
        self.assertEqual(self.board.read()["agents"]["neighbour"]["status"], "running")


class CorruptInboxBudgetTest(unittest.TestCase):
    """Finding 4: garbage is scanned in bounded passes with a resumable quarantine position."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)
        self.inbox = self.hooks.inbox
        self.path = self.inbox.path("sess-b")

    def qpos(self):
        return json.loads(self.inbox.qpos_path("sess-b").read_text("utf-8"))["pos"]

    def test_a_garbage_inbox_is_scanned_in_budgeted_passes_and_resumes(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        garbage = b"\x00" * (4 * inbox_mod.MAX_SCAN_BYTES)
        self.path.write_bytes(garbage)

        previous = 0
        for turn in range(4):
            started = time.perf_counter()
            self.assertIsNone(self.hooks.pre_llm_call(session_id="sess-b", turn_id="t%d" % turn))
            self.assertLess(time.perf_counter() - started, 0.05)
            current = self.qpos()
            self.assertGreater(current, previous)
            self.assertLessEqual(current - previous, inbox_mod.MAX_SCAN_BYTES)
            previous = current
        self.assertEqual(previous, len(garbage))
        self.assertFalse(self.inbox.pos_path("sess-b").exists(),
                         "quarantine must not advance the delivery commit position")

        # A quiet fifth turn does not rescan the quarantined bytes.
        started = time.perf_counter()
        self.assertIsNone(self.hooks.pre_llm_call(session_id="sess-b", turn_id="t4"))
        self.assertLess(time.perf_counter() - started, 0.05)
        self.assertEqual(self.qpos(), len(garbage))

        # A good message appended after the garbage is still delivered.
        self.inbox.append("sess-b", "sess-a", "late but good")
        out = self.hooks.pre_llm_call(session_id="sess-b", turn_id="t5")
        self.assertIsNotNone(out)
        self.assertIn("late but good", out["context"])

    def test_a_cli_receipt_after_a_quarantined_prefix_still_confirms(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b"\x00" * (2 * inbox_mod.MAX_SCAN_BYTES))
        self.inbox.scan("sess-b", budget=inbox_mod.MAX_SCAN_BYTES)  # leaves qpos at 64 KiB
        self.inbox.append("sess-b", "sess-a", "good after garbage")
        result, token = self.inbox._scan("sess-b", limit=inbox_mod.MAX_READ, issue_token=True)
        self.assertEqual(result.position, inbox_mod.MAX_SCAN_BYTES)
        self.assertEqual([r["text"] for r in result.records], ["good after garbage"])
        self.assertTrue(token)
        self.assertTrue(self.inbox.confirm(token))


class StopFabricationTest(unittest.TestCase):
    """Finding 9: an unknown child id with an unreadable continuation row must not create a record."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.board = registry.Board(registry.default_root(self.home))
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)

    def snapshot(self):
        return {str(path): (path.stat().st_mtime_ns, path.read_bytes())
                for path in (self.board.path, self.board.render_path) if path.exists()}

    def test_an_unreadable_continuation_and_unknown_id_leave_the_board_untouched(self):
        self.hooks.subagent_start(**support.start_payload())
        (self.home / "state.db").mkdir()  # not a readable SQLite file
        before = self.snapshot()

        self.hooks.subagent_stop(**support.stop_payload(child_session_id="rotated"))

        data = self.board.read()["agents"]
        self.assertNotIn("rotated", data)
        self.assertEqual(data["sub-1"]["status"], "running")
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
