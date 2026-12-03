"""Private grant/fence behavior; executables below are local stdin fixtures, never models."""

# pyright: reportMissingImports=false

import dataclasses
import json
import os
import sys
from unittest.mock import patch

from test_kanban_heartbeat_admission import KanbanAdmission

BACKEND = '''#!{python}
import json, os, pathlib, sqlite3, sys, time
root = pathlib.Path(os.environ["FIXTURE_ROOT"])
with (root / "launches").open("a") as f:
    f.write(json.dumps(sys.argv) + "\\n")
line = sys.stdin.readline()
if not line:
    sys.exit(19)
with sqlite3.connect(os.environ["FIXTURE_RECEIPTS"]) as db:
    count = db.execute("SELECT count(*) FROM tracked_runs WHERE phase != 'resolved'").fetchone()[0]
(root / "received").write_text(json.dumps([line, count]))
time.sleep(float(os.environ.get("FIXTURE_DELAY", "0.1")))
if os.environ.get("FIXTURE_SUCCESS"):
    print(json.dumps({{"type":"result", "result":"no explicit card verdict"}}), flush=True)
elif "--mode" in sys.argv:
    print(json.dumps({{"type":"message_end", "message":{{"role":"assistant", "stopReason":"error", "errorMessage":"rate limit"}}}}), flush=True)
    print(json.dumps({{"type":"agent_settled"}}), flush=True)
else:
    print(json.dumps({{"type":"result", "is_error":True, "result":"rate limit"}}), flush=True)
'''


class KanbanFence(KanbanAdmission):
    def grant(self, backend="pi"):
        self.setup_admission()
        with self.turn():
            return self.admit(backend=backend)

    def step(self, grant):
        from harnessrunner.api import StepSpec

        bank = self.scratch / "bank"
        bank.mkdir(exist_ok=True)
        return StepSpec(grant.step_id, "executor", grant.backend, grant.model, None, "private work content", None, None,
                        bank / "step.md", self.workspace, bank, False, 0, 3, None, "fixture", "low")

    def prepared(self, step):
        from harnessrunner.adapters import Plan
        from harnessrunner.prepare import Prepared
        from harnessrunner.profiles import Profile

        binary = self.scratch / "fixture-backend"
        binary.write_text(BACKEND.format(python=sys.executable))
        binary.chmod(0o700)
        profile = Profile(step.harness, str(binary), {}, {}, {}, {}, {"rate_limit": ("rate limit",)}, (), ())
        base = {"step_file": step.step_file, "harness": step.harness, "model": "fixture", "effort": None,
                    "auth_method": "none", "structured": None, "schema_errors": (), "fallback_used": None}
        env = {**os.environ, "FIXTURE_ROOT": str(self.scratch), "FIXTURE_RECEIPTS": str(self.scratch / "receipts.db")}
        return Prepared(profile, base, Plan(str(binary), step.prompt, None, None, None, self.scratch), env)

    def tracker(self, sessions, step, grant=None):
        from heartbeat.messengers import HarnessTracker
        from heartbeat.store import Store

        assert grant is not None
        return HarnessTracker(sessions, Store(self.scratch / "receipts.db"), step, grant.owner, grant=grant)

    async def test_unverified_changed_expired_or_replaced_claim_cannot_publish(self):
        grant = self.grant()
        step = self.step(grant)
        grant.begin(step)
        with patch("harnessrunner.kanban._process_fingerprint", return_value=None), self.assertRaises(ValueError):
            grant.publish(os.getpid())
        for field, value in (("claim_lock", "other"), ("assignee", "other"), ("claim_expires", 1),
                             ("current_run_id", 999)):
            with self.subTest(field=field):
                original = self.conn.execute(f"SELECT {field} FROM tasks WHERE id = ?", (self.task,)).fetchone()[0]
                with self.conn:
                    self.conn.execute(f"UPDATE tasks SET {field} = ? WHERE id = ?", (value, self.task))
                with self.assertRaises(ValueError):
                    grant.publish(os.getpid())
                with self.conn:
                    self.conn.execute(f"UPDATE tasks SET {field} = ? WHERE id = ?", (original, self.task))
        self.assertNotIn("spawned", [e.kind for e in self.kb.list_events(self.conn, self.task)])

    async def test_successful_fence_publishes_exact_pid_run_and_stock_fingerprint_once(self):
        from hermes_cli import kanban_db_dispatch as kbd

        grant = self.grant()
        grant.begin(self.step(grant))
        grant.publish(os.getpid())
        row = self.conn.execute("SELECT worker_pid, worker_started_at FROM task_runs WHERE id = ?", (grant.run,)).fetchone()
        self.assertEqual(tuple(row), (os.getpid(), kbd._process_fingerprint(os.getpid())))
        with self.assertRaises(ValueError):
            grant.publish(os.getpid())
        self.assertEqual([e.kind for e in self.kb.list_events(self.conn, self.task)].count("spawned"), 1)
        grant.check_current()

    async def test_one_use_step_identity_and_board_path_are_pinned(self):
        grant = self.grant()
        step = self.step(grant)
        for changed in (dataclasses.replace(step, task_id=self.task), dataclasses.replace(step, session_id="resume"),
                        dataclasses.replace(step, cwd=self.scratch), dataclasses.replace(step, harness="codex")):
            with self.assertRaises(ValueError):
                grant.begin(changed)
        grant.begin(step)
        with self.assertRaises(ValueError):
            grant.begin(step)
        replacement = self.scratch / "wrong.db"
        replacement.touch()
        with patch.object(self.kb, "kanban_db_path", return_value=replacement), self.assertRaises(ValueError):
            grant.before_spawn()

    async def test_real_runner_live_adapters_receipt_precedes_stdin_and_never_relaunch(self):
        from harnessrunner.runner import Runner
        from heartbeat import escalation
        from heartbeat.store import Store

        grant = self.grant(backend="claude-code")
        step = self.step(grant)
        runner = Runner()
        with patch("harnessrunner.runner.prepare", return_value=self.prepared(step)), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker):
            result = runner.run_step(step, _kanban=grant)
        received, receipts = json.loads((self.scratch / "received").read_text())
        self.assertIn(step.prompt, received)
        self.assertEqual(receipts, 1)
        launches = (self.scratch / "launches").read_text().splitlines()
        self.assertEqual(len(launches), 1)
        self.assertNotIn(step.prompt, launches[0])
        self.assertNotEqual(result.exit_status, 0)
        self.assertEqual(escalation.active(Store(self.scratch / "receipts.db")), [])
        self.assertEqual(self.card().status, "ready")
        with self.assertRaises(ValueError):
            runner.resume(step.task_id)
        with self.assertRaises(ValueError):
            runner.run_step(step)

    async def test_real_pi_runner_does_not_idle_stop_or_fallback(self):
        from harnessrunner.runner import Runner

        grant = self.grant()
        step = self.step(grant)
        with patch("harnessrunner.runner.prepare", return_value=self.prepared(step)), \
                patch("harnessrunner.runner._heartbeat_tracker", side_effect=self.tracker):
            result = Runner().run_step(step, _kanban=grant)
        self.assertNotEqual(result.exit_status, 0)
        self.assertTrue((self.scratch / "received").exists())
        self.assertEqual(len((self.scratch / "launches").read_text().splitlines()), 1)

    async def test_bound_live_refuses_all_sends_instead_of_queue_or_interrupt_resume(self):
        from harnessrunner.live import Live

        grant = self.grant()
        active = Live(grant=grant)
        for mode in ("steer", "queue", "interrupt"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                active.send(grant.step_id, "do not relaunch", mode)
        self.assertEqual(active.queued, [])
        self.assertIsNone(active.interrupt)

    async def test_freshness_rejects_another_database_with_identical_task_run_token(self):
        from heartbeat import escalation
        from heartbeat.store import Store

        grant = self.grant()
        step = self.step(grant)
        grant.begin(step)
        tracker = self.tracker(__import__("harnessrunner.store", fromlist=["SessionStore"]).SessionStore(), step, grant)
        from harnessrunner.ownership import process_start

        tracker.save(step.task_id, session_id="fixture-session", pgid=os.getpid(), started=process_start(os.getpid()))
        store = Store(self.scratch / "receipts.db")
        item, = escalation.active(store)
        wrong = self.scratch / "wrong-board.db"
        with __import__("sqlite3").connect(wrong) as dest:
            self.conn.backup(dest)
        with patch.object(self.kb, "kanban_db_path", return_value=wrong):
            self.assertFalse(escalation.fresh(store, item))


def load_tests(loader, _suite, _pattern):
    return loader.suiteClass(KanbanFence(name) for name in KanbanFence.__dict__ if name.startswith("test_"))
