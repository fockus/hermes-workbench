"""G2: top-level sessions are first-class board entries, and the session hooks are per-turn.

Hermes fires ``on_session_end`` at every turn finalisation (agent/turn_finalizer.py:916, docs
hooks.md:476); only ``on_session_finalize`` marks a session over. A per-turn event carries the
session id and nothing else, exactly like the child session id a subagent's per-turn end carries,
so it may only touch entries that are ``kind=session`` and keyed by that id.
"""

import json
import os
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

AGED = "2026-01-01T00:00:00+00:00"


class SessionHooksTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)

    def read(self):
        return json.loads(self.board.path.read_text("utf-8"))

    def age(self, key):
        """Rewrite one entry's ``updated_at`` into the past, so a later write must bump it."""
        data = self.read()
        data["agents"][key]["updated_at"] = AGED
        self.board.path.write_text(json.dumps(data), "utf-8")

    # -- registration --------------------------------------------------

    def test_session_start_creates_a_running_entry(self):
        self.hooks.on_session_start(session_id="sess-tg", model="m", platform="telegram")
        entry = self.read()["agents"]["sess-tg"]
        self.assertEqual(entry["kind"], "session")
        self.assertEqual(entry["agent_id"], "sess-tg")
        self.assertEqual(entry["session_id"], "sess-tg")
        self.assertEqual(entry["platform"], "telegram")
        self.assertEqual(entry["status"], "running")
        self.assertTrue(entry["task"])  # a short placeholder when the payload has no message

    def test_session_start_ignores_a_subagent_child_session(self):
        # The child agent runs its own first turn, and its session id already names a subagent entry.
        self.hooks.subagent_start(**support.start_payload())
        before = self.read()["agents"]["sub-1"]
        self.hooks.on_session_start(session_id="sess-child", model="m", platform="cli")
        data = self.read()["agents"]
        self.assertEqual(list(data), ["sub-1"])
        self.assertEqual(data["sub-1"]["kind"], "subagent")
        self.assertEqual(data["sub-1"]["status"], "running")                  # still the running child
        self.assertEqual(data["sub-1"]["updated_at"], before["updated_at"])   # and untouched

    def test_session_open_creates_a_session_entry(self):
        self.hooks.on_session_open(session_id="sess-acp", platform="acp", reason="open")
        entry = self.read()["agents"]["sess-acp"]
        self.assertEqual(entry["kind"], "session")
        self.assertEqual(entry["agent_id"], "sess-acp")
        self.assertEqual(entry["session_id"], "sess-acp")
        self.assertEqual(entry["platform"], "acp")
        self.assertEqual(entry["status"], "running")
        self.assertTrue(entry["task"])  # a short placeholder when the payload has no message
        self.assertEqual(entry["project"], "")
        self.assertEqual(entry["parent_session_id"], "")
        self.assertEqual(entry["parent_subagent_id"], "")

    def test_session_open_uses_the_first_user_message_as_task(self):
        self.hooks.on_session_open(session_id="sess-tg", platform="telegram",
                                   first_user_message="Fix\nthe  deploy")
        self.assertEqual(self.read()["agents"]["sess-tg"]["task"], "Fix the deploy")

    def test_session_open_without_optional_fields_still_registers(self):
        self.hooks.on_session_open(session_id="sess-min")
        entry = self.read()["agents"]["sess-min"]
        self.assertEqual(entry["kind"], "session")
        self.assertEqual(entry["platform"], "cli")  # falls back to the context surface
        self.assertEqual(entry["project"], "")
        self.assertEqual(entry["role"], "")

    # -- per-turn end: liveness only -----------------------------------

    def test_per_turn_end_keeps_the_session_running_and_bumps_last_seen(self):
        self.hooks.on_session_start(session_id="sess-tg", platform="telegram")
        self.age("sess-tg")
        self.hooks.on_session_end(session_id="sess-tg", completed=True, failed=False,
                                  interrupted=False, model="m", platform="telegram")
        entry = self.read()["agents"]["sess-tg"]
        self.assertEqual(entry["status"], "running")   # a turn ending is not a session ending
        self.assertEqual(entry["stopped_at"], "")
        self.assertNotEqual(entry["updated_at"], AGED)  # last_seen was bumped
        self.assertEqual(entry["platform"], "telegram")

    def test_per_turn_end_never_touches_a_subagent_entry(self):
        # Regression: a child's per-turn end carries the CHILD session id, which the subagent entry
        # stores; matching by session_id would rewrite kind/status of the subagent (the collision).
        self.hooks.subagent_start(**support.start_payload())
        before = self.read()["agents"]["sub-1"]
        self.hooks.on_session_end(session_id="sess-child", completed=True, platform="cli")
        data = self.read()["agents"]
        self.assertEqual(list(data), ["sub-1"])          # no session entry was created
        entry = data["sub-1"]
        self.assertEqual(entry["kind"], "subagent")      # kind unchanged
        self.assertEqual(entry["status"], "running")     # status unchanged
        self.assertEqual(entry["updated_at"], before["updated_at"])

    def test_per_turn_end_never_touches_a_subagent_entry_keyed_by_its_session(self):
        # subagent_start falls back to the child session id as the agent id when the payload has no
        # subagent id, so the subagent entry can literally be keyed by the session id.
        self.hooks.subagent_start(**support.start_payload(child_subagent_id=None))
        self.hooks.on_session_end(session_id="sess-child", completed=True, platform="cli")
        self.hooks.on_session_finalize(session_id="sess-child", platform="cli")
        entry = self.read()["agents"]["sess-child"]
        self.assertEqual(entry["kind"], "subagent")
        self.assertEqual(entry["status"], "running")

    def test_per_turn_end_first_sighting_is_a_running_session(self):
        # A messaging session whose start the board missed (a reset, a plugin loaded mid-session)
        # is still a session: it lands as running, never as a finished one.
        self.hooks.on_session_end(session_id="tg-1", completed=True, platform="telegram")
        entry = self.read()["agents"]["tg-1"]
        self.assertEqual(entry["kind"], "session")
        self.assertEqual(entry["status"], "running")
        self.assertEqual(entry["platform"], "telegram")
        self.assertEqual(entry["stopped_at"], "")

    def test_per_turn_end_ignores_the_completion_flags(self):
        # The payload's completed/failed/interrupted flags describe a TURN, not the session: even with
        # all three set, the entry stays running and only its last_seen moves.
        self.hooks.on_session_start(session_id="sess-flags", platform="telegram")
        self.age("sess-flags")
        self.hooks.on_session_end(session_id="sess-flags", completed=True, failed=True,
                                  interrupted=True, platform="telegram")
        entry = self.read()["agents"]["sess-flags"]
        self.assertEqual(entry["status"], "running")
        self.assertEqual(entry["stopped_at"], "")
        self.assertNotEqual(entry["updated_at"], AGED)

    def test_a_per_turn_end_after_finalize_never_resurrects_the_session(self):
        self.hooks.on_session_start(session_id="sess-acp", platform="acp")
        self.hooks.on_session_finalize(session_id="sess-acp", platform="acp")
        final = self.read()["agents"]["sess-acp"]
        self.hooks.on_session_end(session_id="sess-acp", completed=False, platform="acp")
        entry = self.read()["agents"]["sess-acp"]
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["stopped_at"], final["stopped_at"])
        self.assertEqual(entry["updated_at"], final["updated_at"])

    def test_a_per_turn_end_never_revives_a_finished_session_in_any_status(self):
        for status in registry.STOP_STATUSES:
            with self.subTest(status=status):
                sid = "sess-" + status
                self.hooks.on_session_start(session_id=sid, platform="cli")
                self.hooks.on_session_finalize(session_id=sid, platform="cli")
                data = self.read()
                data["agents"][sid]["status"] = status
                self.board.path.write_text(json.dumps(data), "utf-8")
                self.hooks.on_session_end(session_id=sid, completed=True, platform="cli")
                self.assertEqual(self.read()["agents"][sid]["status"], status)

    def test_a_stale_session_returns_to_running_on_its_next_turn(self):
        # Documented semantics: stale means quiet, not finished, so a turn proves the session alive and
        # stale -> running is the one revival allowed; every finished status stays finished.
        self.hooks.on_session_start(session_id="sess-tg", platform="telegram")
        self.age("sess-tg")
        self.assertEqual(len(self.board.sweep()), 1)
        self.assertEqual(self.read()["agents"]["sess-tg"]["status"], "stale")
        self.hooks.on_session_end(session_id="sess-tg", platform="telegram")
        entry = self.read()["agents"]["sess-tg"]
        self.assertEqual(entry["status"], "running")
        self.assertEqual(entry["stopped_at"], "")

    # -- finalize: the only completion ---------------------------------

    def test_finalize_completes_the_session(self):
        self.hooks.on_session_start(session_id="sess-acp", platform="acp")
        self.hooks.on_session_finalize(session_id="sess-acp", platform="acp")
        entry = self.read()["agents"]["sess-acp"]
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["kind"], "session")
        self.assertTrue(entry["stopped_at"])

    def test_finalize_never_creates_or_completes_a_subagent_entry(self):
        self.hooks.subagent_start(**support.start_payload())
        self.hooks.on_session_finalize(session_id="sess-child", platform="cli")
        data = self.read()["agents"]
        self.assertEqual(list(data), ["sub-1"])
        self.assertEqual(data["sub-1"]["kind"], "subagent")
        self.assertEqual(data["sub-1"]["status"], "running")

    def test_finalize_with_an_unknown_session_writes_nothing(self):
        self.hooks.on_session_finalize(session_id="never-seen", platform="cli")
        self.assertEqual(self.board.query(scope="all"), [])
        # "Writes nothing" is literal: on an empty bank neither file is created.
        self.assertFalse(self.board.path.exists())
        self.assertFalse(self.board.render_path.exists())

    def test_end_and_finalize_round_trip(self):
        # The real order at teardown: the turn ends (liveness), then the boundary finalizes.
        self.hooks.on_session_start(session_id="sess-cli", platform="cli")
        self.hooks.on_session_end(session_id="sess-cli", completed=True, platform="cli")
        self.hooks.on_session_finalize(session_id="sess-cli", platform="cli")
        self.assertEqual(self.read()["agents"]["sess-cli"]["status"], "completed")

    def test_sessions_and_subagents_are_distinguished_by_kind(self):
        self.hooks.subagent_start(**support.start_payload())
        self.hooks.on_session_open(session_id="sess-acp", platform="acp")
        data = self.read()["agents"]
        self.assertEqual(data["sub-1"]["kind"], "subagent")
        self.assertEqual(data["sess-acp"]["kind"], "session")

    def test_register_registers_session_hooks_and_plugin_yaml_declares_them(self):
        with tempfile.TemporaryDirectory() as tmp:  # register() must never point at the real bank
            real_home = plugin._hermes_home
            plugin._hermes_home = lambda: Path(tmp)
            try:
                ctx = support.FakeCtx()
                plugin.register(ctx)
                self.assertEqual(ctx.hooks[0][1].__self__.board.path,
                                 Path(tmp) / ".memory-bank" / "agents" / "board.json")
            finally:
                plugin._hermes_home = real_home
        names = [name for name, _cb in ctx.hooks]
        self.assertEqual(names, ["subagent_start", "subagent_stop", "on_session_start",
                                 "on_session_open", "on_session_end", "on_session_finalize",
                                 "pre_llm_call", "post_llm_call",
                                 "pre_api_request", "post_api_request"])
        manifest = (support.PLUGIN_DIR / "plugin.yaml").read_text("utf-8")
        for name in names:
            self.assertIn(name, manifest)
        self.assertNotIn("on_session_reset", manifest)
        schema = ctx.tools[0]["schema"]["parameters"]["properties"]
        self.assertIn("project", schema)


class NoOpWriteTest(unittest.TestCase):
    """J2: an event that changes nothing must not rewrite either file (nor create them)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)

    def read(self):
        return json.loads(self.board.path.read_text("utf-8"))

    def snapshot(self):
        """Both files as (mtime_ns, bytes): a no-op must leave both exactly as they were."""
        return {str(path): (os.stat(path).st_mtime_ns, path.read_bytes())
                for path in (self.board.path, self.board.render_path)}

    def age(self, key):
        data = self.read()
        data["agents"][key]["updated_at"] = AGED
        self.board.path.write_text(json.dumps(data), "utf-8")

    def test_a_guarded_child_session_end_leaves_the_files_untouched(self):
        self.hooks.subagent_start(**support.start_payload())
        before = self.snapshot()
        self.hooks.on_session_end(session_id="sess-child", completed=True, platform="cli")
        self.assertEqual(self.snapshot(), before)  # same mtime_ns and same bytes
        self.assertEqual(list(self.read()["agents"]), ["sub-1"])

    def test_a_per_turn_end_after_finalize_leaves_the_files_untouched(self):
        self.hooks.on_session_start(session_id="sess-acp", platform="acp")
        self.hooks.on_session_finalize(session_id="sess-acp", platform="acp")
        before = self.snapshot()
        self.hooks.on_session_end(session_id="sess-acp", completed=True, platform="acp")
        self.assertEqual(self.snapshot(), before)

    def test_an_unknown_finalize_creates_no_files(self):
        self.hooks.on_session_finalize(session_id="never-seen", platform="cli")
        self.assertFalse(self.board.path.exists())
        self.assertFalse(self.board.render_path.exists())

    def test_a_real_change_still_commits(self):
        self.hooks.on_session_start(session_id="sess-tg", platform="telegram")
        self.age("sess-tg")  # AGED, so the touch is a visible change, not a same-second no-op
        before = self.snapshot()
        time.sleep(0.01)
        self.hooks.on_session_end(session_id="sess-tg", platform="telegram")
        after = self.snapshot()
        self.assertNotEqual(after[str(self.board.path)][0], before[str(self.board.path)][0])
        self.assertNotEqual(after[str(self.board.render_path)][0], before[str(self.board.render_path)][0])
        self.assertNotEqual(self.read()["agents"]["sess-tg"]["updated_at"], AGED)


class CrossKindGuardTest(unittest.TestCase):
    """J5: a start/stop for a key owned by the other kind is refused, never a conversion."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)

    def read(self):
        return json.loads(self.board.path.read_text("utf-8"))

    def snapshot(self):
        return {str(path): (os.stat(path).st_mtime_ns, path.read_bytes())
                for path in (self.board.path, self.board.render_path)}

    def test_a_subagent_start_never_converts_a_live_session_entry(self):
        self.hooks.on_session_start(session_id="sess-live", platform="telegram")
        before = self.read()["agents"]["sess-live"]
        self.hooks.subagent_start(**support.start_payload(child_subagent_id="sess-live",
                                                          child_session_id="sess-child"))
        data = self.read()["agents"]
        self.assertEqual(list(data), ["sess-live"])   # no new entry was keyed anywhere
        self.assertEqual(data["sess-live"], before)   # kind, status and updated_at: untouched
        self.assertEqual(data["sess-live"]["kind"], "session")

    def test_a_subagent_stop_fallback_never_converts_a_live_session_entry(self):
        # The real subagent_stop payload has no child subagent id: the fallback key is the session id.
        self.hooks.on_session_start(session_id="sess-live", platform="telegram")
        before = self.read()["agents"]["sess-live"]
        files = self.snapshot()
        self.hooks.subagent_stop(**support.stop_payload(child_session_id="sess-live"))
        data = self.read()["agents"]
        self.assertEqual(list(data), ["sess-live"])
        self.assertEqual(data["sess-live"], before)
        self.assertEqual(data["sess-live"]["kind"], "session")
        self.assertEqual(data["sess-live"]["status"], "running")
        self.assertEqual(self.snapshot(), files)      # refused before any write, like a no-op


if __name__ == "__main__":
    unittest.main()
