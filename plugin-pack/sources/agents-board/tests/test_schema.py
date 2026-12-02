"""G3/G4: project filter, canonical fields, lock name, render clip and the retention cap."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from . import support
except ImportError:
    import support

plugin = support.load()
registry = plugin.registry


class SchemaTest(unittest.TestCase):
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

    def test_lock_file_is_board_lock(self):
        self.start()
        self.assertTrue((self.board.root / ".board.lock").exists())
        self.assertFalse((self.board.root / ".lock").exists())

    def test_both_parent_ids_are_stored_without_collapsing(self):
        self.start(agent_id="kid", parent_id="", parent_session_id="sess-parent",
                   parent_subagent_id="parent-sub")
        entry = self.read()["agents"]["kid"]
        self.assertEqual(entry["parent_session_id"], "sess-parent")
        self.assertEqual(entry["parent_subagent_id"], "parent-sub")
        self.assertEqual(entry["parent_id"], "parent-sub")  # render/compat: nearest parent

    def test_project_is_stored_and_filters_queries(self):
        self.start(agent_id="a", session_id="sa", project="hermes-workbench")
        self.start(agent_id="b", session_id="sb")
        self.assertEqual(self.read()["agents"]["b"]["project"], "")  # documented default
        self.assertEqual([e["agent_id"] for e in self.board.query(scope="all", project="hermes-workbench")],
                         ["a"])
        self.assertEqual([e["agent_id"] for e in self.board.query(scope="all", project="")], ["b"])
        self.assertEqual(self.board.query(scope="all", project="missing"), [])

    def test_project_is_read_from_the_payload_when_a_caller_supplies_it(self):
        # H2: the core payload carries no project today, so the board stores "" until a payload key
        # appears; these are the optional keys the hook already reads.
        hooks = plugin.Hooks(support.FakeCtx(), self.board)
        hooks.subagent_start(**support.start_payload(project="hermes-workbench"))
        hooks.subagent_start(**support.start_payload(child_subagent_id="sub-2", child_session_id="sess-2",
                                                     project_id="proj-9"))
        hooks.subagent_start(**support.start_payload(child_subagent_id="sub-3", child_session_id="sess-3",
                                                     project_name="from-name"))
        hooks.on_session_open(session_id="sess-1", platform="acp", project="hermes-workbench")
        agents = self.read()["agents"]
        self.assertEqual(agents["sub-1"]["project"], "hermes-workbench")
        self.assertEqual(agents["sub-2"]["project"], "proj-9")
        self.assertEqual(agents["sub-3"]["project"], "from-name")
        self.assertEqual(agents["sess-1"]["project"], "hermes-workbench")

    def test_real_payloads_store_the_empty_project(self):
        # Neither subagent_start (delegate_tool.py:396-403) nor on_session_open (session_open.py:88)
        # carries a project key today: the filter still works, and its default value is "".
        hooks = plugin.Hooks(support.FakeCtx(), self.board)
        hooks.subagent_start(**support.start_payload())
        hooks.on_session_open(session_id="sess-2", platform="acp")
        agents = self.read()["agents"]
        self.assertEqual(agents["sub-1"]["project"], "")
        self.assertEqual(agents["sess-2"]["project"], "")
        self.assertEqual(len(self.board.query(scope="all", project="")), 2)

    def test_render_task_column_is_160_characters(self):
        self.assertEqual(registry.TASK_COL, 160)
        self.assertEqual(registry.MAX_TASK, 200)
        self.start(task="word " * 100)
        row = [line for line in self.board.render().splitlines() if line.startswith("| sub-1 ")][0]
        task_cell = row.split("|")[5].strip()
        self.assertLessEqual(len(task_cell), registry.TASK_COL)

    def test_tool_row_carries_kind_and_project(self):
        self.start(project="hermes-workbench")
        hooks = plugin.Hooks(support.FakeCtx(), self.board)
        out = json.loads(hooks.tool({"scope": "all"}))
        row = out["agents"][0]
        self.assertEqual(row["kind"], "subagent")
        self.assertEqual(row["project"], "hermes-workbench")
        self.assertIn("parent_session_id", row)
        self.assertIn("parent_subagent_id", row)

    def test_tool_filters_by_project_including_the_empty_default(self):
        self.start(agent_id="a", session_id="sa", project="hermes-workbench")
        self.start(agent_id="b", session_id="sb")
        hooks = plugin.Hooks(support.FakeCtx(), self.board)
        out = json.loads(hooks.tool({"scope": "all", "project": "hermes-workbench"}))
        self.assertEqual([row["agent_id"] for row in out["agents"]], ["a"])
        out = json.loads(hooks.tool({"scope": "all", "project": ""}))
        self.assertEqual([row["agent_id"] for row in out["agents"]], ["b"])


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")

    def seed(self, finished, running):
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        fresh = datetime.now(timezone.utc)  # running entries must be fresh, or the sweep stales them first
        agents = {}
        for i in range(finished):
            key = "c%04d" % i
            agents[key] = {
                "agent_id": key, "kind": "subagent", "parent_id": "", "parent_session_id": "",
                "parent_subagent_id": "", "session_id": key, "subagent_id": key, "role": "leaf",
                "task": "old task %d" % i, "status": "completed", "platform": "cli", "profile": "default",
                "project": "", "created_at": (base + timedelta(seconds=i)).isoformat(timespec="seconds"),
                "updated_at": (base + timedelta(seconds=i)).isoformat(timespec="seconds"),
                "stopped_at": (base + timedelta(seconds=i)).isoformat(timespec="seconds"),
                "duration_ms": 1, "summary": "done", "transcript_path": "", "step_path": "",
            }
        for i in range(running):
            key = "r%d" % i
            stamp = (fresh - timedelta(seconds=running - i)).isoformat(timespec="seconds")
            agents[key] = dict(agents["c0000"], agent_id=key, session_id=key, subagent_id=key,
                               task="live task %d" % i, status="running", stopped_at="",
                               duration_ms=None, summary="", created_at=stamp, updated_at=stamp)
        self.board.path.parent.mkdir(parents=True, exist_ok=True)
        self.board.path.write_text(json.dumps({"version": 1, "updated_at": "", "agents": agents}), "utf-8")

    def test_cap_prunes_oldest_finished_and_keeps_every_running_entry(self):
        self.assertEqual(registry.MAX_ENTRIES, 2000)
        self.seed(finished=2097, running=3)
        self.board.start(agent_id="new", session_id="s-new", task="trigger a write")
        data = self.board.read()["agents"]
        self.assertEqual(len(data), 2000)
        self.assertEqual(data["new"]["status"], "running")
        for key in ("r0", "r1", "r2"):
            self.assertIn(key, data)
            self.assertEqual(data[key]["status"], "running")  # fresh, so never swept into the prune set
        self.assertNotIn("c0000", data)   # oldest finished entries pruned first
        self.assertNotIn("c0100", data)
        self.assertIn("c0101", data)
        self.assertIn("c2096", data)      # newest finished entries survive

    def test_prune_never_drops_a_running_entry_even_when_it_is_the_oldest(self):
        # Direct invariant: the sweep is bypassed here on purpose, so a running entry can be the oldest
        # row on the board. Prune by timestamp alone would drop it; by status it never can.
        base = datetime(2025, 1, 1, tzinfo=timezone.utc)
        last = (base + timedelta(days=1)).isoformat(timespec="seconds")
        agents = {}
        for i in range(2097):
            key = "c%04d" % i
            agents[key] = {"agent_id": key, "kind": "subagent", "status": "completed",
                           "session_id": key, "created_at": last, "updated_at": last,
                           "stopped_at": last}
        for i in range(3):
            key = "r%d" % i
            stamp = (base + timedelta(seconds=i)).isoformat(timespec="seconds")  # older than every c*
            agents[key] = {"agent_id": key, "kind": "subagent", "status": "running",
                           "session_id": key, "created_at": stamp, "updated_at": stamp, "stopped_at": ""}
        board = {"version": 1, "updated_at": "", "agents": agents}
        self.assertEqual(registry.Board._prune(board), 100)
        self.assertEqual(len(board["agents"]), 2000)
        for key in ("r0", "r1", "r2"):
            self.assertIn(key, board["agents"])
        self.assertNotIn("c0000", board["agents"])

    def test_a_board_under_the_cap_is_untouched(self):
        self.seed(finished=10, running=1)
        self.board.start(agent_id="new", session_id="s-new")
        self.assertEqual(len(self.board.read()["agents"]), 12)


if __name__ == "__main__":
    unittest.main()
