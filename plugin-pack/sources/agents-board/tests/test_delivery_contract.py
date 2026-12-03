"""Stage 2 redo: the delivery contract the verifier rejected on (K1-K7).

Each class is one fix of the redo brief:

* ``BoardResolutionScriptTest`` (K1) — ``mb-inbox.sh`` resolves ids through ``board.json`` exactly
  like ``agents_msg``, for send and read, and an external raw id stays verbatim;
* ``PendingCountTest`` (K2) — a header at exactly the limit says nothing extra (5 pending, 5 read);
* ``AtLeastOnceTest`` (K3) — ``pre_llm_call`` stages, ``post_llm_call`` commits: a crashed or vetoed
  turn redelivers, a completed one does not;
* ``SafeKeyTest`` (K4) — sanitized ids carry the reserved ``san-`` prefix and are refused at the tool
  and script boundaries;
* ``TornTailTest`` (K5) — leading-newline records quarantine a killed writer's partial segment;
* ``PeekContractTest`` (K6) — unidirectional goal match, ``MIN_GOAL_MATCH``, ``candidates`` on ties;
* ``CliEdgeTest`` (K7) — a leading-dash text still sends and the read cap names the overflow.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:  # package import under ``unittest discover`` from the plugin root
    from . import support
except ImportError:  # top-level import under ``discover -s tests``
    import support

plugin = support.load()
registry = plugin.registry
inbox_mod = plugin.inbox
frame = plugin.frame

STAMP_RE = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mb-inbox.sh"


class DeliverySignalTest(unittest.TestCase):
    def test_a_confirmed_request_commits_only_when_the_turn_finalizes(self):
        with tempfile.TemporaryDirectory() as root:
            hooks = plugin.Hooks(support.FakeCtx(), registry.Board(Path(root) / "agents"))
            hooks.inbox.append("receiver", "sender", "one")
            block = hooks.pre_llm_call(session_id="receiver", turn_id="t1")["context"]
            hooks.pre_api_request(turn_id="t1", api_request_id="api",
                                  request_messages=[{"role": "user", "content": block}])
            self.assertTrue(hooks.inbox.has_new("receiver"))
            hooks.post_api_request(turn_id="t1", api_request_id="api")
            # The request was answered, but the turn is not over: nothing is committed yet.
            self.assertTrue(hooks.inbox.has_new("receiver"))
            hooks.post_llm_call(turn_id="t1")
            self.assertFalse(hooks.inbox.has_new("receiver"))

    def test_finalizing_discards_the_stage_without_committing(self):
        with tempfile.TemporaryDirectory() as root:
            hooks = plugin.Hooks(support.FakeCtx(), registry.Board(Path(root) / "agents"))
            hooks.inbox.append("receiver", "sender", "one")
            block = hooks.pre_llm_call(session_id="receiver", turn_id="t1")["context"]
            hooks.post_llm_call(turn_id="t1")
            support.provider_receipt(hooks, "t1", block)
            self.assertTrue(hooks.inbox.has_new("receiver"))


class ScriptCase(unittest.TestCase):
    """A throwaway ``$HERMES_HOME`` and the real script run against it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.env = {**os.environ, "HERMES_HOME": str(self.home)}
        self.agents = self.home / ".memory-bank" / "agents"
        self.board = registry.Board(self.agents)
        self.inbox_dir = self.agents / "inbox"

    def run_script(self, *args):
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                              env=self.env, timeout=30)

    def inbox_file(self, key):
        return self.inbox_dir / (key + ".md")


class BoardResolutionScriptTest(ScriptCase):
    """K1: the shell writer resolves ids through the board, like agents_msg does."""

    def test_send_to_an_agent_id_lands_in_its_session_inbox(self):
        self.board.start(agent_id="sub-1", session_id="sess-child", role="leaf", task="work")
        sent = self.run_script("send", "sub-1", "hello")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertTrue(self.inbox_file("sess-child").exists())
        self.assertFalse(self.inbox_file("sub-1").exists())

    def test_the_child_session_pre_llm_call_delivers_what_the_script_sent(self):
        self.board.start(agent_id="sub-1", session_id="sess-child", role="leaf", task="work")
        self.assertEqual(self.run_script("send", "sub-1", "ping from the shell").returncode, 0)
        hooks = plugin.Hooks(support.FakeCtx(), registry.Board(self.agents))
        block = hooks.pre_llm_call(session_id="sess-child", user_message="hi", turn_id="t1")["context"]
        self.assertIn('"ping from the shell"', block)
        self.assertIn('from "external"', block)

    def test_read_resolves_the_same_way_for_agent_and_session_ids(self):
        self.board.start(agent_id="sub-1", session_id="sess-child", role="leaf", task="work")
        self.assertEqual(self.run_script("send", "sub-1", "for the child").returncode, 0)
        by_agent = self.run_script("read", "sub-1")
        self.assertEqual(by_agent.returncode, 0, by_agent.stderr)
        self.assertIn("for the child", by_agent.stdout)
        by_session = self.run_script("read", "sess-child")
        self.assertIn("for the child", by_session.stdout)  # no --clear-read: still unread

    def test_an_external_raw_id_is_still_verbatim(self):
        sent = self.run_script("send", "ext-client", "hello external")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertTrue(self.inbox_file("ext-client").exists())
        self.assertIn("hello external", self.run_script("read", "ext-client").stdout)


class PendingCountTest(unittest.TestCase):
    """K2: the count after the delivered batch is exact at the boundary."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)
        self.inbox = self.hooks.inbox

    def test_exactly_five_pending_says_nothing_more(self):
        for i in range(5):
            self.inbox.append("sess-b", "sess-a", "m%d" % i)
        block = self.hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="t1")["context"]
        self.assertEqual(block.count('from "sess-a"'), 5)
        self.assertNotIn("more pending", block)

    def test_six_pending_says_exactly_one_more(self):
        for i in range(6):
            self.inbox.append("sess-b", "sess-a", "m%d" % i)
        block = self.hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="t1")["context"]
        self.assertEqual(block.count('from "sess-a"'), 5)
        self.assertIn("1 more pending", block)
        self.assertNotIn("2 more pending", block)

    def test_read_from_at_exactly_fifty_reports_zero_remaining(self):
        for i in range(50):
            self.inbox.append("sess-b", "sess-a", "m%d" % i)
        out = json.loads(self.hooks.msg({"read_from": "sess-b"}, session_id="sess-b"))
        self.assertEqual(out["count"], 50)
        self.assertEqual(out["remaining"], 0)

    def test_read_from_at_fifty_one_reports_exactly_one_remaining(self):
        for i in range(51):
            self.inbox.append("sess-b", "sess-a", "m%d" % i)
        out = json.loads(self.hooks.msg({"read_from": "sess-b"}, session_id="sess-b"))
        self.assertEqual(out["count"], 50)
        self.assertEqual(out["remaining"], 1)


class AtLeastOnceTest(unittest.TestCase):
    """K3: pre stages, post commits; a turn that never finishes redelivers."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)
        self.inbox = self.hooks.inbox

    def pre(self, session_id="sess-b", turn_id="t1"):
        out = self.hooks.pre_llm_call(session_id=session_id, user_message="hi", turn_id=turn_id)
        self.block = out["context"] if out else None
        return out

    def post(self, turn_id="t1"):
        return support.provider_receipt(self.hooks, turn_id, self.block)

    def text(self):
        return self.inbox.path("sess-b").read_text("utf-8")

    def test_a_completed_turn_delivers_once_and_advances(self):
        self.inbox.append("sess-b", "sess-a", "one")
        self.assertIn("one", self.pre()["context"])
        self.assertIsNone(self.post())  # post returns nothing; it only advances
        self.assertEqual(int(self.inbox.pos_path("sess-b").read_text("utf-8")),
                         len(self.text().encode("utf-8")))
        self.assertIsNone(self.pre())

    def test_pre_never_touches_the_position_file(self):
        self.inbox.append("sess-b", "sess-a", "one")
        self.inbox.pos_path("sess-b").write_text("0", "utf-8")
        self.assertIsNotNone(self.pre())
        self.assertEqual(self.inbox.pos_path("sess-b").read_text("utf-8"), "0")
        self.assertEqual(self.inbox.read("sess-b")[0][0]["text"], "one")  # still unread
        self.post()
        self.assertEqual(int(self.inbox.pos_path("sess-b").read_text("utf-8")),
                         len(self.text().encode("utf-8")))

    def test_a_crashed_turn_redelivers_on_the_next_turn(self):
        self.inbox.append("sess-b", "sess-a", "one")
        first = self.pre()["context"]
        # The process died before post_llm_call: a fresh Hooks (fresh process memory) reads again.
        restarted = plugin.Hooks(support.FakeCtx(), registry.Board(self.board.root))
        again = restarted.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="t2")["context"]
        self.assertEqual(first.splitlines()[:-1], again.splitlines()[:-1])
        support.provider_receipt(restarted, "t2", again)
        self.assertIsNone(restarted.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="t3"))

    def test_a_vetoed_turn_redelivers_on_the_next_turn(self):
        self.inbox.append("sess-b", "sess-a", "one")
        out = self.pre()
        self.assertNotIn("action", out)  # this plugin never vetoes; another plugin's block discards it
        # action:block makes the core drop every pre result; post_llm_call never fires.
        self.assertEqual(self.inbox.pos_path("sess-b").read_text("utf-8") if
                         self.inbox.pos_path("sess-b").exists() else "0", "0")
        again = self.pre(turn_id="t2")["context"]
        self.assertIn("one", again)

    def test_a_vetoed_turn_that_still_finalizes_does_not_commit(self):
        self.inbox.append("sess-b", "sess-a", "one")
        self.pre()
        self.hooks.post_llm_call(session_id="sess-b", turn_id="t1")
        self.assertFalse(self.inbox.pos_path("sess-b").exists())
        self.assertIn("one", self.pre(turn_id="t2")["context"])

    def test_an_older_withheld_row_does_not_block_a_later_turn(self):
        self.inbox.append("sess-b", "sess-a", "one")
        self.pre()
        self.hooks.pre_api_request(turn_id="t1", api_request_id="real-request", request_messages=[
            {"role": "user", "content": "[Message withheld: policy hook blocked it.]"},
            {"role": "assistant", "content": "blocked"},
            {"role": "user", "content": "a new prompt\n" + self.block}])
        self.hooks.post_api_request(turn_id="t1", api_request_id="real-request")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertEqual(int(self.inbox.pos_path("sess-b").read_text("utf-8")),
                         len(self.text().encode("utf-8")))

    def test_the_five_delivered_are_committed_and_the_rest_wait(self):
        for i in range(8):
            self.inbox.append("sess-b", "sess-a", "m%d" % i)
        first = self.pre()["context"]
        self.assertEqual(first.count('from "sess-a"'), 5)
        self.assertIn("3 more pending", first)
        self.post()
        second = self.pre(turn_id="t2")["context"]
        self.assertEqual(second.count('from "sess-a"'), 3)
        self.post(turn_id="t2")
        self.assertIsNone(self.pre(turn_id="t3"))

    def test_a_message_arriving_between_pre_and_post_is_not_lost(self):
        self.inbox.append("sess-b", "sess-a", "one")
        self.pre()
        self.inbox.append("sess-b", "sess-a", "two")
        self.post()
        self.assertEqual([r["text"] for r in self.inbox.read("sess-b")[0]], ["two"])

    def test_post_without_a_staged_turn_is_a_silent_no_op(self):
        self.inbox.append("sess-b", "sess-a", "one")
        self.hooks.post_llm_call(session_id="sess-b", turn_id="unknown")
        self.assertFalse(self.inbox.pos_path("sess-b").exists())
        self.assertIn("one", self.pre()["context"])

    def test_post_never_raises(self):
        with mock.patch.object(inbox_mod.Inbox, "commit", side_effect=OSError("disk on fire")):
            self.inbox.append("sess-b", "sess-a", "one")
            self.pre()
            self.assertIsNone(self.post())


class SafeKeyTest(unittest.TestCase):
    """K4: ids that need sanitizing are prefixed ``san-`` and that prefix is reserved."""

    def test_a_degenerate_id_gets_the_reserved_prefix_and_a_digest(self):
        key = inbox_mod.safe_key("..")
        self.assertRegex(key, r"^san-agent-[0-9a-f]{8}$")
        self.assertEqual(inbox_mod.safe_key(".."), key)

    def test_distinct_ids_never_collide(self):
        keys = {inbox_mod.safe_key(value) for value in
                ("..", "../..", "a b", "a*b", "a?b", "-", ".", "sess-1", "agent@host:1")}
        self.assertEqual(len(keys), 9)
        self.assertTrue(all(key.startswith("san-") for key in keys
                            if key not in ("sess-1", "agent@host:1")))

    def test_a_legit_id_is_unchanged(self):
        self.assertEqual(inbox_mod.safe_key("sess-1"), "sess-1")
        self.assertEqual(inbox_mod.safe_key("agent@host:8080"), "agent@host:8080")

    def test_the_tool_rejects_a_raw_san_prefixed_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            hooks = plugin.Hooks(support.FakeCtx(), registry.Board(Path(tmp) / "agents"))
            for args in ({"to": "san-agent-deadbeef", "text": "x"},
                         {"read_from": "san-sess-12345678"}):
                out = json.loads(hooks.msg(args, session_id="sess-a"))
                self.assertEqual(out["error"], "reserved_prefix", args)
            self.assertFalse(hooks.inbox.dir.exists())


class TornTailTest(unittest.TestCase):
    """K5: leading-newline records, one append write, torn segments quarantined and counted."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.inbox = inbox_mod.Inbox(self.board.root)

    def path(self):
        return self.inbox.path("sess-b")

    def test_a_record_has_distinct_start_and_terminal_boundaries(self):
        self.inbox.append("sess-b", "sess-a", "hello")
        raw = self.path().read_bytes()
        self.assertTrue(raw.startswith(b"\x1eMB1 "))
        self.assertTrue(raw.endswith(b"\x1f\n"))
        self.assertEqual(raw.count(b"\n"), 1)

    def test_a_killed_writer_leaves_a_segment_the_next_record_quarantines(self):
        self.inbox.append("sess-b", "sess-a", "first")
        with open(self.path(), "ab") as stream:  # a writer killed mid-record: no trailing newline
            stream.write(b"\n2026-12-02T10:00:01+00:00 sess-a -")
        self.inbox.append("sess-b", "bob", "second")
        records, remaining = self.inbox.read("sess-b")
        self.assertEqual([r["text"] for r in records], ["first", "second"])
        self.assertEqual(records[-1]["from"], "bob")
        self.assertEqual(remaining, 0)
        self.assertEqual(self.inbox.scan("sess-b").skipped, 0)  # both consumed

    def test_the_skipped_count_names_the_torn_segment(self):
        self.path().parent.mkdir(parents=True, exist_ok=True)
        self.path().write_bytes(
            b"\n2026-12-02T10:00:00+00:00 sess-a -> good\n"
            b"\n2026-12-02T10:00:01+00:00 sess-a -\n")  # the next record's leading newline bounds it
        scan = self.inbox.scan("sess-b")
        self.assertEqual([r["text"] for r in scan.records], ["good"])
        self.assertEqual(scan.skipped, 1)
        self.assertIn("skipped 1 torn segments", frame.messages(scan.records, 0, scan.skipped))

    def test_read_from_reports_the_torn_count(self):
        self.path().parent.mkdir(parents=True, exist_ok=True)
        self.path().write_bytes(
            b"\n2026-12-02T10:00:00+00:00 sess-a -> good\n"
            b"\n2026-12-02T10:00:01+00:00 sess-a -\n")
        hooks = plugin.Hooks(support.FakeCtx(), self.board)
        out = json.loads(hooks.msg({"read_from": "sess-b"}, session_id="sess-b"))
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["skipped"], 1)
        self.assertIn("skipped 1 torn segments", out["reason"])

    def test_an_old_format_file_still_reads(self):
        self.path().parent.mkdir(parents=True, exist_ok=True)
        self.path().write_text(
            "2026-12-02T10:00:00+00:00 sess-a -> one\n"
            "2026-12-02T10:00:01+00:00 sess-a -> two\n", "utf-8")
        records, remaining = self.inbox.read("sess-b")
        self.assertEqual([r["text"] for r in records], ["one", "two"])
        self.assertEqual(remaining, 0)
        self.assertEqual(self.inbox.scan("sess-b").skipped, 0)

    def test_a_mixed_file_reads_both_formats(self):
        self.path().parent.mkdir(parents=True, exist_ok=True)
        self.path().write_bytes(
            b"2026-12-02T10:00:00+00:00 sess-a -> old\n"
            b"\n2026-12-02T10:00:01+00:00 sess-a -> new\n")
        self.assertEqual([r["text"] for r in self.inbox.read("sess-b")[0]], ["old", "new"])


class PeekContractTest(unittest.TestCase):
    """K6: one-way goal match, MIN_GOAL_MATCH documented, candidates on an equal-newest tie."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.board = registry.Board(self.home / ".memory-bank" / "agents")
        context = support.FakeCtx({"tools": {"allow_cross_inbox": True}})
        self.hooks = plugin.Hooks(context, self.board)
        self.live = self.home / "cache" / "delegation" / "live"

    def manifest(self, deleg, started, goal, log_text="working"):
        folder = self.live / deleg
        folder.mkdir(parents=True)
        log = folder / "task-0.log"
        log.write_text(log_text + "\n", "utf-8")
        (folder / "manifest.json").write_text(json.dumps({
            "delegation_id": deleg, "started": started,
            "tasks": [{"index": 0, "goal": goal, "log": str(log), "status": "running"}]}), "utf-8")
        return log

    def test_a_shorter_goal_never_matches_a_longer_task(self):
        self.manifest("deleg_rev", "2026-12-02 10:00:00", "Refactor the parser")
        self.board.start(agent_id="sub-1", session_id="sess-child",
                         task="Refactor the parser and run its tests")
        out = json.loads(self.hooks.peek({"agent_id": "sub-1"}, session_id="observer"))
        self.assertEqual(out["error"], "peek_unresolved")  # reverse direction is gone

    def test_a_task_shorter_than_the_goal_floor_is_unresolved_by_design(self):
        self.manifest("deleg_short", "2026-12-02 10:00:00", "short task that would match")
        self.board.start(agent_id="sub-1", session_id="sess-child", task="short task")
        self.assertLess(len("short task"), plugin.peek.MIN_GOAL_MATCH)
        out = json.loads(self.hooks.peek({"agent_id": "sub-1"}, session_id="observer"))
        self.assertEqual(out["error"], "peek_unresolved")

    def test_equal_newest_candidates_are_counted(self):
        self.manifest("deleg_a", "2026-12-02 10:00:00", "Refactor the parser and run its tests")
        self.manifest("deleg_b", "2026-12-02 10:00:00", "Refactor the parser and run its tests")
        self.board.start(agent_id="sub-1", session_id="sess-child",
                         task="Refactor the parser and run its tests")
        out = json.loads(self.hooks.peek({"agent_id": "sub-1"}, session_id="observer"))
        self.assertEqual(out["candidates"], 2)
        self.assertIn("working", out["transcript"])

    def test_a_single_candidate_has_no_candidates_field(self):
        self.manifest("deleg_a", "2026-12-02 10:00:00", "Refactor the parser and run its tests")
        self.board.start(agent_id="sub-1", session_id="sess-child",
                         task="Refactor the parser and run its tests")
        out = json.loads(self.hooks.peek({"agent_id": "sub-1"}, session_id="observer"))
        self.assertNotIn("candidates", out)

    def test_a_newer_manifest_wins_over_an_older_match(self):
        self.manifest("deleg_old", "2026-12-02 09:00:00", "Refactor the parser and run its tests",
                      "old text")
        self.manifest("deleg_new", "2026-12-02 11:00:00", "Refactor the parser and run its tests",
                      "new text")
        self.board.start(agent_id="sub-1", session_id="sess-child",
                         task="Refactor the parser and run its tests")
        out = json.loads(self.hooks.peek({"agent_id": "sub-1"}, session_id="observer"))
        self.assertIn("new text", out["transcript"])
        self.assertNotIn("candidates", out)


class CliEdgeTest(ScriptCase):
    """K7: a leading-dash text still sends; the 50-line read cap names the overflow."""

    def test_a_leading_dash_text_is_sent(self):
        sent = self.run_script("send", "sess-b", "-hello")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertIn(" external -> -hello", self.inbox_file("sess-b").read_text("utf-8"))

    def test_a_leading_dash_text_with_urgent_parses_in_either_order(self):
        # The flag after the text used to be swallowed by the ``--`` that protects "-hello": the
        # parser then saw a third positional and exited 2. Known send flags are lifted first.
        for key, args in (("sess-b", ["send", "sess-b", "-hello", "--urgent"]),
                          ("sess-c", ["send", "sess-c", "--urgent", "-hello"])):
            with self.subTest(args=args):
                sent = self.run_script(*args)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertIn(" !U -> -hello", self.inbox_file(key).read_text("utf-8"))

    def test_urgent_alone_without_text_stays_a_usage_error(self):
        sent = self.run_script("send", "sess-b", "--urgent")
        self.assertEqual(sent.returncode, 2)
        self.assertFalse(self.inbox_file("sess-b").exists())

    def test_the_literal_separator_still_sends_a_dash_text_with_urgent(self):
        sent = self.run_script("send", "sess-b", "--urgent", "--", "-hello")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertIn(" !U -> -hello", self.inbox_file("sess-b").read_text("utf-8"))

    def test_the_read_cap_names_how_many_more_wait(self):
        box = inbox_mod.Inbox(self.agents)
        for i in range(55):
            box.append("sess-b", "sess-a", "m%d" % i)
        read = self.run_script("read", "sess-b")
        self.assertEqual(read.returncode, 0, read.stderr)
        messages = [line for line in read.stdout.splitlines() if " -> " in line]
        self.assertEqual(len(messages), 50)
        self.assertIn("5 more", read.stdout)


if __name__ == "__main__":
    unittest.main()
