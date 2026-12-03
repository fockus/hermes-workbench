"""The hook callbacks and the agents_board tool: real payloads in, board state and compact JSON out."""

import json
import tempfile
import time
import unittest
from pathlib import Path

try:  # package import under ``unittest discover`` from the plugin root
    from . import support
except ImportError:  # top-level import under ``discover -s tests``
    import support

plugin = support.load()
registry = plugin.registry


class HooksTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.ctx = support.FakeCtx()
        self.hooks = plugin.Hooks(self.ctx, self.board)

    def read(self):
        return json.loads(self.board.path.read_text("utf-8"))

    def test_start_hook_writes_a_running_entry(self):
        self.hooks.subagent_start(**support.start_payload())
        entry = self.read()["agents"]["sub-1"]
        self.assertEqual(entry["status"], "running")
        self.assertEqual(entry["task"], "Refactor the parser and run its tests")
        self.assertEqual(entry["role"], "leaf")
        self.assertEqual(entry["session_id"], "sess-child")
        self.assertEqual(entry["subagent_id"], "sub-1")
        self.assertEqual(entry["parent_id"], "sess-parent")
        self.assertEqual(entry["platform"], "cli")
        self.assertEqual(entry["profile"], "default")

    def test_nested_start_records_the_parent_subagent(self):
        self.hooks.subagent_start(**support.start_payload(
            parent_subagent_id="parent-sub", child_subagent_id="kid", child_session_id="sess-kid"))
        entry = self.read()["agents"]["kid"]
        self.assertEqual(entry["parent_id"], "parent-sub")

    def test_stop_hook_updates_the_entry(self):
        self.hooks.subagent_start(**support.start_payload())
        self.hooks.subagent_stop(**support.stop_payload())
        entry = self.read()["agents"]["sub-1"]
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["duration_ms"], 1234)
        self.assertEqual(entry["summary"], "Done: the parser is refactored and its tests pass")
        self.assertTrue(entry["stopped_at"])
        self.assertEqual(entry["role"], "leaf")

    def test_hooks_never_raise(self):
        self.hooks.subagent_start()
        self.hooks.subagent_stop()
        self.hooks.subagent_start(child_goal="no ids at all")
        self.assertEqual(self.board.query(scope="all"), [])

    def test_register_registers_the_hooks_and_the_tool_in_a_temp_bank(self):
        # The real bank must never be touched by the suite: point the default root at a throwaway home
        # before register() builds its Hook owner, then fire a hook into that temp bank.
        with tempfile.TemporaryDirectory() as tmp:
            real_home = plugin._hermes_home
            plugin._hermes_home = lambda: Path(tmp)
            try:
                ctx = support.FakeCtx()
                plugin.register(ctx)
                start = ctx.hooks[0][1]
                self.assertEqual(start.__self__.board.path,
                                 Path(tmp) / ".memory-bank" / "agents" / "board.json")
                start(**support.start_payload())
                self.assertTrue((Path(tmp) / ".memory-bank" / "agents" / "board.json").exists())
            finally:
                plugin._hermes_home = real_home
        self.assertEqual([name for name, _cb in ctx.hooks],
                         ["subagent_start", "subagent_stop", "on_session_start", "on_session_open",
                          "on_session_end", "on_session_finalize", "pre_llm_call", "post_llm_call",
                                                                   "pre_api_request", "post_api_request"])
        self.assertEqual([(kind, callback.__name__) for kind, callback in ctx.middleware],
                         [("llm_request", "llm_request")])
        self.assertEqual([tool["name"] for tool in ctx.tools],
                         ["agents_board", "agents_msg", "agents_peek"])
        self.assertEqual({tool["toolset"] for tool in ctx.tools}, {"agents-board"})
        tool = ctx.tools[0]
        self.assertEqual(tool["name"], "agents_board")
        self.assertEqual(tool["toolset"], "agents-board")
        self.assertEqual(tool["schema"]["parameters"]["properties"]["scope"]["enum"], ["active", "all"])
        self.assertEqual(tool["schema"]["parameters"]["properties"]["k"]["maximum"], plugin.MAX_K)

    def test_tool_returns_active_agents_and_hides_summaries(self):
        self.hooks.subagent_start(**support.start_payload())
        self.hooks.subagent_start(**support.start_payload(
            child_subagent_id="sub-2", child_session_id="sess-2", child_role="orchestrator"))
        self.hooks.subagent_stop(**support.stop_payload(child_subagent_id="sub-2", child_session_id="sess-2"))
        out = json.loads(self.hooks.tool({"scope": "active"}))
        self.assertIn("untrusted", out["notice"])
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["agents"][0]["agent_id"], "sub-1")
        self.assertNotIn("summary", out["agents"][0])

    def test_tool_all_scope_filters_and_keeps_small_summaries(self):
        self.hooks.subagent_start(**support.start_payload())
        self.hooks.subagent_stop(**support.stop_payload())
        out = json.loads(self.hooks.tool({"scope": "all", "status": "completed", "k": 2}))
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["agents"][0]["summary"], "Done: the parser is refactored and its tests pass")
        out = json.loads(self.hooks.tool({"scope": "all", "platform": "telegram"}))
        self.assertEqual(out["count"], 0)

    def test_tool_rejects_an_unknown_status(self):
        out = json.loads(self.hooks.tool({"status": "nope"}))
        self.assertIn("error", out)

    def test_tool_survives_a_corrupt_board(self):
        self.board.path.parent.mkdir(parents=True, exist_ok=True)
        self.board.path.write_text("[]", "utf-8")
        out = json.loads(self.hooks.tool({}))
        self.assertEqual(out["count"], 0)


class LatencyTest(unittest.TestCase):
    """The hook budget: a subagent_stop callback is serialised on the parent's thread (hooks.md:1333)."""

    def test_hook_p95_is_under_50ms(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = registry.Board(Path(tmp) / "agents")
            hooks = plugin.Hooks(support.FakeCtx(), board)
            timings = []
            for i in range(100):
                payload = support.start_payload(child_subagent_id="sub-%d" % i,
                                                child_session_id="sess-%d" % i)
                start = time.perf_counter()
                hooks.subagent_start(**payload)
                timings.append((time.perf_counter() - start) * 1000)
                payload = support.stop_payload(child_session_id="sess-%d" % i,
                                               child_summary="done %d" % i)
                start = time.perf_counter()
                hooks.subagent_stop(**payload)
                timings.append((time.perf_counter() - start) * 1000)
        ordered = sorted(timings)
        p95 = ordered[int(len(ordered) * 0.95) - 1]
        self.assertLess(p95, 50.0, "hook callback p95 is %.2fms" % p95)


if __name__ == "__main__":
    unittest.main()
