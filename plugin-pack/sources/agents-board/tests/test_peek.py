"""File admission, bounded output and native-session scoping for Peeker."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from . import support
except ImportError:
    import support

peek = support.load().peek
FAKE_TOKEN = "ghp_" + "UnitTestToken0123456789"
GOAL = "Refactor the synthetic parser"
AGENT = "agent-one"
SESSION = "session-one"


class BoardFixture:
    def __init__(self):
        self.entry = {"kind": "subagent", "agent_id": AGENT, "session_id": SESSION, "task": GOAL}
        self.reads = 0

    def read(self):
        self.reads += 1
        return {"agents": {AGENT: self.entry.copy()}}


class PeekTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sandbox = Path(temp.name)
        self.home = self.sandbox / "profile"
        self.transcripts = self.home / "transcripts"
        self.live = self.home / "cache" / "delegation" / "live"
        self.transcripts.mkdir(parents=True)
        self.live.mkdir(parents=True)
        self.board = BoardFixture()
        self.peeker = peek.Peeker(self.board, self.home)

    def put(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def tail(self, **hints):
        self.board.entry.update({key: str(path) for key, path in hints.items()})
        return self.peeker.tail(AGENT)

    def manifest(self, path, log=None):
        return self.put(path, json.dumps({"started": "2026-01-01",
            "tasks": [{"index": 0, "status": "running", "goal": GOAL, "log": str(log or "")}]}))

    def db(self, home=None):
        self.board.entry["kind"] = "session"
        db = sqlite3.connect((home or self.home) / "state.db")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT COLLATE NOCASE, "
                   "role TEXT, content TEXT)")
        return db

    def db_message(self, db, text, role="user", session=SESSION):
        db.execute("INSERT INTO messages (session_id, role, content) VALUES (?,?,?)", (session, role, text))
        db.commit()

    def test_explicit_transcript_can_use_either_approved_directory(self):
        for directory in (self.transcripts, self.live / "job"):
            with self.subTest(directory=directory):
                path = self.put(directory / "allowed.log", "allowed line\n")
                result = self.tail(transcript_path=path)
                self.assertEqual(result["lines"], ["allowed line"])
                self.assertEqual(result["source"]["path"], str(path))

    def test_transcript_hint_outside_the_approved_roots_is_ignored(self):
        fixture = self.put(self.home / "transcripts-copy" / "other.log", "other fixture\n")
        for path in (fixture, self.transcripts / ".." / fixture.parent.name / fixture.name):
            with self.subTest(path=path):
                self.assertEqual(self.tail(transcript_path=path).get("error"), "peek_unresolved")

    def test_transcript_rejects_symlink_components_even_within_the_root(self):
        target = self.put(self.transcripts / "actual" / "sample.log", "fixture line\n")
        alias = self.transcripts / "file-alias.log"
        alias.symlink_to(target)
        directory = self.transcripts / "directory-alias"
        directory.symlink_to(target.parent, target_is_directory=True)
        for path in (alias, directory / target.name):
            with self.subTest(path=path):
                self.assertEqual(self.tail(transcript_path=path).get("error"), "peek_unresolved")

    def test_transcript_skips_directory_and_non_regular_fd(self):
        path = self.transcripts / "fixture.fifo"
        os.mkfifo(path)
        # Keep the fixture open so the baseline blocking open can also terminate in RED.
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        for candidate in (self.transcripts, path):
            with self.subTest(path=candidate):
                self.assertEqual(self.tail(transcript_path=candidate).get("error"), "peek_unresolved")

    def test_manifest_log_must_be_in_delegation_live(self):
        path = self.put(self.transcripts / "sample.log", "ordinary transcript\n")
        self.manifest(self.live / "job" / "manifest.json", path)
        self.assertEqual(self.tail().get("error"), "peek_unresolved")

    def test_live_manifest_does_not_follow_symlinked_delegation_directory(self):
        log = self.put(self.live / "other" / "sample.log", "ordinary log\n")
        manifest = self.manifest(self.sandbox / "job" / "manifest.json", log)
        (self.live / "job").symlink_to(manifest.parent, target_is_directory=True)
        self.assertEqual(self.tail().get("error"), "peek_unresolved")

    def test_delegation_root_symlink_is_not_scanned(self):
        self.live.rmdir()
        real = self.sandbox / "live-fixture"
        self.put(real / "job" / "task-0.log", "ordinary log\n")
        self.manifest(real / "job" / "manifest.json", self.live / "job" / "task-0.log")
        self.live.symlink_to(real, target_is_directory=True)
        self.assertEqual(self.tail().get("error"), "peek_unresolved")

    def test_step_hint_is_limited_to_delegation_live_and_no_symlinks(self):
        transcript = self.put(self.transcripts / "sample.log", "ordinary transcript\n")
        other = self.manifest(self.transcripts / "manifest.json")
        alias = self.live / "manifest.json"
        alias.symlink_to(other)
        for path in (other, alias):
            with self.subTest(path=path):
                self.assertIsNone(self.tail(transcript_path=transcript, step_path=path)["step"])

    def test_oversized_manifest_is_ignored_by_both_readers(self):
        log = self.put(self.live / "job" / "task-0.log", "ordinary log\n")
        manifest = self.manifest(log.with_name("manifest.json"), log)
        with manifest.open("ab") as stream:
            stream.write(b" " * (1024 * 1024))
        self.assertEqual(self.tail().get("error"), "peek_unresolved")
        self.assertIsNone(self.tail(transcript_path=log, step_path=manifest)["step"])

    def test_text_rows_drop_an_incomplete_window_and_scrub_before_display_clipping(self):
        log = self.put(self.transcripts / "fixture.log", "x" * (peek.MAX_TAIL_BYTES + 1))
        self.assertEqual(self.tail(transcript_path=log).get("error"), "peek_unresolved")
        line = "x" * (peek.MAX_LINE - 6) + " " + FAKE_TOKEN
        self.put(log, line + "\n")
        shown = self.tail(transcript_path=log)["lines"][0]
        self.assertEqual(len(shown), peek.MAX_LINE)
        self.assertNotIn("ghp_", shown)

    def test_log_and_step_output_scrub_text_and_metadata_paths(self):
        directory = self.live / FAKE_TOKEN
        log = self.put(directory / "task-0.log", "text " + FAKE_TOKEN + "\n")
        manifest = self.put(directory / "manifest.json", json.dumps({"started": "now", "tasks": [
            {"index": 0, "status": "running " + FAKE_TOKEN, "exit_reason": {"nested": FAKE_TOKEN},
             "goal": GOAL, "log": str(log)},
            {"index": 1, "status": "finished", "exit_reason": "x" * 600},
        ]}))
        result = self.tail(step_path=manifest)
        self.assertEqual(result["lines"], ["text [redacted]"])
        self.assertEqual(result["step"]["tasks"][0],
                         {"index": 0, "status": "running [redacted]", "exit_reason": None})
        self.assertLessEqual(len(result["step"]["tasks"][1]["exit_reason"]), peek.MAX_LINE)
        self.assertNotIn(FAKE_TOKEN, json.dumps(result))

    def test_unresolved_reason_scrubs_requested_id(self):
        self.assertNotIn(FAKE_TOKEN, self.peeker.tail(FAKE_TOKEN)["reason"])

    def test_state_db_rejects_a_symlink(self):
        other_home = self.sandbox / "other-profile"
        other_home.mkdir()
        db = self.db(other_home)
        self.db_message(db, "fixture outside this profile")
        db.close()
        (self.home / "state.db").symlink_to(other_home / "state.db")
        self.assertEqual(self.tail().get("error"), "peek_unresolved")

    def test_state_db_rejects_non_regular_or_symlinked_sidecars(self):
        db = self.db()
        self.db_message(db, "ordinary text")
        target = self.put(self.sandbox / "empty-fixture", "")
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                path = self.home / ("state.db" + suffix)
                path.symlink_to(target)
                try:
                    self.assertEqual(self.tail().get("error"), "peek_unresolved")
                finally:
                    path.unlink()
        (self.home / "state.db-shm").mkdir()
        self.assertEqual(self.tail().get("error"), "peek_unresolved")

    def test_state_db_sees_uncheckpointed_wal_rows_in_a_literal_profile_path(self):
        home = self.sandbox / "profile #? name"
        home.mkdir()
        db = self.db(home)
        self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db_message(db, "from live WAL")
        self.assertGreater((home / "state.db-wal").stat().st_size, 0)
        result = peek.Peeker(self.board, home).tail(AGENT)
        self.assertEqual(result.get("lines"), ["[user] from live WAL"])

    def test_state_db_bounds_bytes_and_scrubs_only_user_assistant_text(self):
        db = self.db()
        self.db_message(db, "recent " + FAKE_TOKEN)
        self.db_message(db, "bounded " + " " * (1024 * 1024) + "beyond bound", "assistant")
        self.db_message(db, b"binary fixture", "assistant")
        self.db_message(db, "tool text", "tool")
        self.assertEqual(self.tail()["lines"], ["[user] recent [redacted]", "[assistant] bounded"])

    def test_connector_is_read_only_and_returns_none_when_main_db_is_missing(self):
        self.assertIsNone(peek.open_state_db(self.home))
        writer = self.db()
        self.db_message(writer, "synthetic row")
        reader = peek.open_state_db(self.home)
        self.assertIsNotNone(reader)
        self.addCleanup(reader.close)
        self.assertEqual(reader.execute("SELECT content FROM messages").fetchone(), ("synthetic row",))
        with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
            reader.execute("DELETE FROM messages")

    def test_session_mismatch_is_rejected_before_sources_after_one_board_read(self):
        with patch.object(self.peeker, "_step", side_effect=AssertionError("step opened")):
            result = self.peeker.tail(AGENT, caller_session_id="other-session")
        self.assertEqual(result.get("error"), "peek_unresolved")
        self.assertEqual(self.board.reads, 1)

    def test_session_peek_ignores_hints_and_reads_only_exact_db_rows_for_either_kind(self):
        log = self.put(self.transcripts / "sample.log", "hint-only line\n")
        step = self.manifest(self.live / "job" / "manifest.json")
        self.board.entry.update(transcript_path=str(log), step_path=str(step))
        db = self.db()
        self.db_message(db, "native session line")
        self.db_message(db, "case-variant fixture", session=SESSION.upper())
        self.db_message(db, "other session fixture", session="other-session")
        for wrong in (AGENT, SESSION.upper(), SESSION + " ", ""):
            with self.subTest(caller=wrong):
                self.assertEqual(self.peeker.tail(AGENT, caller_session_id=wrong).get("error"),
                                 "peek_unresolved")
        for kind in ("session", "subagent"):
            with self.subTest(kind=kind):
                self.board.entry["kind"] = kind
                with (patch.object(peek, "_tail_file", side_effect=AssertionError("hint opened")),
                      patch.object(self.peeker, "_step", side_effect=AssertionError("step opened")),
                      patch.object(self.peeker, "_live_log", side_effect=AssertionError("live log scanned"))):
                    result = self.peeker.tail(AGENT, caller_session_id=SESSION)
                self.assertEqual(result["source"]["kind"], "session_db")
                self.assertEqual(result["lines"], ["[user] native session line"])
                self.assertIsNone(result["step"])

    def test_session_peek_does_not_fall_back_to_an_explicit_hint_when_db_has_no_rows(self):
        self.db()
        log = self.put(self.transcripts / "sample.log", "hint-only line\n")
        self.assertEqual(self.tail(transcript_path=log)["lines"], ["hint-only line"])
        result = self.peeker.tail(AGENT, caller_session_id=SESSION)
        self.assertEqual(result.get("error"), "peek_unresolved")

    def test_session_scope_disables_goal_only_log_heuristic_but_cli_keeps_it(self):
        log = self.put(self.live / "job" / "task-0.log", "goal-only line\n")
        self.manifest(log.with_name("manifest.json"))
        self.assertEqual(self.tail()["lines"], ["goal-only line"])
        scoped = self.peeker.tail(AGENT, caller_session_id=SESSION)
        self.assertEqual(scoped.get("error"), "peek_unresolved")


if __name__ == "__main__":
    unittest.main()
