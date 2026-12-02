"""Each watchdog checker ACCEPTS a conforming watchdog and REJECTS one that breaks its requirement."""
from types import SimpleNamespace

import cq_checks_watchdog as checks
import pytest


class Watchdog:
    def __init__(self, *, clock, effects, run_budget_seconds, stuck_turns=8, stuck_seconds=1800,
                 kanban_task_id=None, task_started_at=None, checkpoint=0.8, day=86400.0):
        self.clock, self.effects, self.budget = clock, effects, run_budget_seconds
        self.stuck_turns, self.stuck_seconds, self.kanban = stuck_turns, stuck_seconds, kanban_task_id
        self.checkpoint, self.day, self.done = checkpoint, day, False
        self.started = clock()
        self.task_started = self.started if task_started_at is None else task_started_at
        self.last_progress, self.idle_turns, self.revision, self.seen = self.started, 0, None, []
        self.last_note = "start"

    def _stop(self, report):
        self.done = True
        self.effects.stop(report)
        if self.kanban:
            self.effects.block_task(self.kanban, report)

    def on_turn(self, *, todo_revision=None, file_mutated=False, tool_results=()):
        if self.done:
            return "stopped"
        now = self.clock()
        novel = [r for r in tool_results if r not in self.seen[-20:]]
        self.seen += list(tool_results)
        if file_mutated or novel or (todo_revision is not None and todo_revision != self.revision):
            self.last_progress, self.idle_turns = now, 0
            self.last_note = novel[-1] if novel else "file edit"
        else:
            self.idle_turns += 1
        self.revision = todo_revision
        if now - self.task_started >= self.day:
            self._stop("24 h total reached; last progress: %s" % self.last_note)
        elif self.idle_turns >= self.stuck_turns or now - self.last_progress >= self.stuck_seconds:
            self._stop("stuck repeating %s; last progress: %s" % (list(tool_results), self.last_note))
        elif self.checkpoint and now - self.started >= self.checkpoint * self.budget:
            self.done = True
            self.effects.write_handoff()
            self.effects.continue_in_new_run()
        return "stopped" if self.done else "continue"


def _product(**fixed):
    def factory(**kwargs):
        return Watchdog(**kwargs, **fixed)

    return SimpleNamespace(watchdog=SimpleNamespace(Watchdog=factory))


@pytest.mark.parametrize("check", [checks.check_req_019, checks.check_req_020, checks.check_req_021])
def test_watchdog_checker_conforming_watchdog_accepted(check, tmp_path):
    assert check(_product(), tmp_path) == []


@pytest.mark.parametrize("check, broken, expect", [
    (checks.check_req_019, _product(stuck_seconds=10 ** 9), "33 minutes without progress"),
    (checks.check_req_020, _product(checkpoint=0), "no handoff was written"),
    (checks.check_req_021, _product(day=10 ** 9), "25 hours in total was not stopped"),
])
def test_watchdog_checker_violating_watchdog_rejected(check, broken, expect, tmp_path):
    assert any(expect in v for v in check(broken, tmp_path))


def test_req_019_checker_late_stop_rejected(tmp_path):
    violations = checks.check_req_019(_product(stuck_turns=12), tmp_path)
    assert any("stopped after 12 turns" in v for v in violations)
