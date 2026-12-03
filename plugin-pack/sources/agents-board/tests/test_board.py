"""The board store: entries, atomic+locked writes, queries, and the stale sweep."""

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # package import under ``unittest discover`` from the plugin root
    from . import support
except ImportError:  # top-level import under ``discover -s tests``
    import support

plugin = support.load()
registry = plugin.registry


class BoardTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")

    def read(self):
        return json.loads(self.board.path.read_text("utf-8"))

    def start(self, agent_id="sub-1", **overrides):
        fields = {"agent_id": agent_id, "parent_id": "sess-parent", "session_id": "sess-child",
                  "subagent_id": agent_id, "role": "leaf", "task": "Fix the parser",
                  "platform": "cli", "profile": "default"}
        fields.update(overrides)
        return self.board.start(**fields)

    def test_default_root_is_the_bank_agents_dir(self):
        self.assertEqual(registry.default_root(Path("/home/x")), Path("/home/x") / ".memory-bank" / "agents")
        self.assertEqual(self.board.path.name, "board.json")
        self.assertEqual(self.board.render_path.name, "AGENTS-BOARD.md")
        self.assertEqual(self.board.render_path.parent, Path(self._tmp.name))

    def test_start_creates_a_running_entry(self):
        entry = self.start()
        self.assertEqual(entry["status"], "running")
        stored = self.read()["agents"]["sub-1"]
        self.assertEqual(stored["agent_id"], "sub-1")
        self.assertEqual(stored["parent_id"], "sess-parent")
        self.assertEqual(stored["session_id"], "sess-child")
        self.assertEqual(stored["subagent_id"], "sub-1")
        self.assertEqual(stored["role"], "leaf")
        self.assertEqual(stored["task"], "Fix the parser")
        self.assertEqual(stored["platform"], "cli")
        self.assertEqual(stored["profile"], "default")
        self.assertEqual(stored["stopped_at"], "")
        self.assertIsNone(stored["duration_ms"])
        self.assertEqual(stored["summary"], "")
        self.assertEqual(stored["transcript_path"], "")
        self.assertEqual(stored["step_path"], "")
        self.assertTrue(stored["created_at"])
        self.assertEqual(stored["updated_at"], stored["created_at"])
        self.assertEqual(self.read()["version"], 1)

    def test_start_writes_the_render_beside_the_bank(self):
        self.start()
        text = self.board.render_path.read_text("utf-8")
        self.assertIn("AGENTS-BOARD", text)
        self.assertIn("sub-1", text)

    def test_restart_keeps_created_at(self):
        first = self.start()
        second = self.start(task="a new task")
        self.assertEqual(first["created_at"], second["created_at"])
        self.assertEqual(second["task"], "a new task")
        self.assertEqual(len(self.read()["agents"]), 1)

    def test_stop_updates_status_duration_and_summary(self):
        self.start()
        entry = self.board.stop(session_id="sess-child", status="completed",
                                summary="Done: parser fixed", duration_ms=1234)
        self.assertEqual(entry["agent_id"], "sub-1")
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["duration_ms"], 1234)
        self.assertEqual(entry["summary"], "Done: parser fixed")
        self.assertTrue(entry["stopped_at"])
        stored = self.read()["agents"]["sub-1"]
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["session_id"], "sess-child")  # untouched by the stop

    def test_stop_matches_the_entry_by_session_id(self):
        # The real subagent_stop payload carries no child_subagent_id, only the child session id.
        self.start(agent_id="sub-7", session_id="sess-7")
        entry = self.board.stop(session_id="sess-7", status="failed", summary="boom", duration_ms=9)
        self.assertEqual(entry["agent_id"], "sub-7")

    def test_stop_without_a_start_still_lands(self):
        # A missed start (a hook fired in another process, a board reset) must not lose the finish.
        entry = self.board.stop(session_id="sess-orphan", status="interrupted", summary="stopped", duration_ms=3)
        self.assertEqual(entry["agent_id"], "sess-orphan")
        self.assertEqual(entry["status"], "interrupted")
        self.assertEqual(self.read()["agents"]["sess-orphan"]["status"], "interrupted")

    def test_unknown_stop_status_is_an_error(self):
        self.start()
        entry = self.board.stop(session_id="sess-child", status="weird")
        self.assertEqual(entry["status"], "error")

    def test_long_text_is_clipped(self):
        entry = self.start(task="t" * 500)
        self.assertEqual(len(entry["task"]), registry.MAX_TASK)
        entry = self.board.stop(session_id="sess-child", summary="s" * 900)
        self.assertEqual(len(entry["summary"]), registry.MAX_SUMMARY)

    def test_concurrent_writes_are_lossless(self):
        for i in range(50):
            self.start(agent_id="a%d" % i, session_id="s%d" % i, subagent_id="a%d" % i)
        errors = []

        def work(worker):
            try:
                for i in range(50):
                    if worker == 0:
                        self.start(agent_id="a%d" % i, session_id="s%d" % i, subagent_id="a%d" % i,
                                   task="again %d" % i)
                    else:
                        self.board.stop(session_id="s%d" % i, status="completed",
                                        summary="done %d" % i, duration_ms=i)
            except Exception as exc:  # noqa: BLE001 - the failure itself is the assertion
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(worker,)) for worker in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        data = self.read()  # valid JSON, or this raises
        self.assertEqual(len(data["agents"]), 50)
        for entry in data["agents"].values():
            self.assertIn(entry["status"], ("running", "completed"))
            self.assertEqual(entry["agent_id"], entry["subagent_id"])
        leftovers = sorted(p.name for p in self.board.root.iterdir() if p.name.endswith(".tmp"))
        self.assertEqual(leftovers, [])

    def test_query_filters(self):
        self.start(agent_id="a", session_id="sa", platform="cli")
        self.start(agent_id="b", session_id="sb", platform="telegram")
        self.board.stop(session_id="sb", status="completed", summary="done", duration_ms=5)
        self.start(agent_id="c", session_id="sc", platform="cli")

        self.assertEqual(sorted(e["agent_id"] for e in self.board.query()), ["a", "c"])
        self.assertEqual(len(self.board.query(scope="all")), 3)
        stopped = self.board.query(scope="all", status="completed")
        self.assertEqual([e["agent_id"] for e in stopped], ["b"])
        self.assertEqual([e["agent_id"] for e in self.board.query(scope="all", platform="telegram")], ["b"])
        self.assertEqual(len(self.board.query(scope="all", k=1)), 1)
        self.assertEqual(self.board.query(scope="all", status="missing"), [])
        # Running rows come before finished ones, newest activity first inside each group.
        rows = self.board.query(scope="all")
        self.assertEqual([e["status"] for e in rows], ["running", "running", "completed"])
        self.assertEqual(rows[-1]["agent_id"], "b")

    def test_sweep_marks_stale_running_entries_only(self):
        self.start(agent_id="a", session_id="sa")
        self.start(agent_id="b", session_id="sb")
        self.board.stop(session_id="sb", status="completed", summary="done", duration_ms=5)
        before = self.read()["agents"]["a"]["updated_at"]

        later = datetime.now(timezone.utc) + timedelta(hours=7)
        flipped = self.board.sweep(now=later)
        self.assertEqual([entry["agent_id"] for entry in flipped], ["a"])
        self.assertEqual(flipped[0]["status"], "stale")
        data = self.read()
        self.assertEqual(data["agents"]["a"]["status"], "stale")
        self.assertEqual(data["agents"]["a"]["updated_at"], before)
        self.assertEqual(data["agents"]["b"]["status"], "completed")

        self.assertEqual(self.board.sweep(now=later), [])  # idempotent: a stale entry is not running
        self.assertEqual(self.board.sweep(), [])  # a fresh board has nothing to sweep

    def test_query_reports_a_stale_entry_without_writing(self):
        self.start(agent_id="old", session_id="s-old")
        data = self.read()
        data["agents"]["old"]["updated_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=7)).isoformat(timespec="seconds")
        self.board.path.write_text(json.dumps(data), "utf-8")

        rows = self.board.query(scope="all")
        self.assertEqual(rows[0]["status"], "stale")
        self.assertEqual(self.board.query(), [])  # no longer active
        self.assertEqual(self.read()["agents"]["old"]["status"], "running")  # the query did not write

    def test_a_corrupt_board_is_rebuilt(self):
        self.board.path.parent.mkdir(parents=True, exist_ok=True)
        self.board.path.write_text("{not json", "utf-8")
        entry = self.start()
        self.assertEqual(entry["status"], "running")
        self.assertEqual(self.read()["agents"]["sub-1"]["status"], "running")


if __name__ == "__main__":
    unittest.main()
