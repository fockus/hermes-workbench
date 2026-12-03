"""In-process Hermes for the phase 2 integration tests (Task 15): the real plugin registered through a real
``PluginContext`` of a fresh ``PluginManager`` (sa_phase1.Hermes), stock kanban_db in the test's HERMES_HOME firing
its own lifecycle hooks through stock ``invoke_hook``, and stock delegate_task's control actions (steer, continue,
stop: the deliveries) recorded at their seam. A workspace with a Memory Bank holds the team's brief, locks and claims."""

from __future__ import annotations

import json
import sys
import types
from types import SimpleNamespace
from typing import Any

from sa_contract_stock import DelegateRecorder

MAIN = "main"
CREW = ("ann", "bob", "cid")


def card(title: str, verify: str = "true", deps=(), files=()) -> dict:
    return {"title": title, "verify": verify, "depends_on": list(deps), "files": list(files)}


class TeamWorld:
    """The lead (``main``), three named teammates spawned through stock directives and routes, and the stock board."""

    def __init__(self, boot, monkeypatch):
        self.rec = DelegateRecorder(monkeypatch)
        self.h = boot()
        self.kids = {n: self.h.spawn(MAIN, "teammate %s" % n, "sa-%s" % n, name=n) for n in CREW}
        import subagents.team as team

        self.team = team

    def db(self):
        import hermes_cli.kanban_db as kb
        from hermes_cli.kanban_db_connect import connect

        return kb, connect()

    def card(self, task_id: str) -> Any:
        kb, conn = self.db()
        return kb.get_task(conn, task_id)

    def title(self, task_id: str | None) -> str | None:
        return self.card(task_id).title if task_id else None

    def complete(self, task_id: str) -> str:
        """Stock ``complete_task``; stock fires ``kanban_task_completed`` to the plugin's gates itself."""
        kb, conn = self.db()
        assert kb.complete_task(conn, task_id, summary="done")
        return self.card(task_id).status

    def stop(self, name: str) -> None:
        self.h.stop(MAIN, "sa-%s" % name)

    def told(self, name: str) -> list[str]:
        return [str(c.get("message")) for c in self.rec.to("sa-%s" % name)]

    def command(self, text: str) -> str:
        return str(self.h.manager._plugin_commands["team"]["handler"](text, platform="cli", session_id=MAIN))

    def timeout(self, task_id: str) -> str:
        """The claim timeout as stock applies it (release_stale_claims after claim_expires passed)."""
        kb, conn = self.db()
        conn.execute("UPDATE tasks SET claim_expires = 1 WHERE id = ?", (task_id,))
        conn.commit()
        kb.release_stale_claims(conn)
        return self.card(task_id).status


class HarnessRecorder:
    """harness-runner at its package seam (``harnessrunner.Runner().run_step``): every step recorded."""

    def __init__(self, monkeypatch):
        from harnessrunner.api import StepResult, StepSpec

        self.steps: list = []
        steps = self.steps

        class Runner:
            def run_step(self, step):
                steps.append(step)
                return StepResult("ported", step.step_file, "hs-1", step.harness, step.model or "", step.effort,
                                  "api", None, (), None, None, 0)

        monkeypatch.setitem(sys.modules, "harnessrunner", types.SimpleNamespace(Runner=Runner, StepSpec=StepSpec))


class BackgroundStock:
    """Stock delegate_task for background spawns behind the registered provider: each task routed by stock's own
    resolver (sa_phase1.Hermes.route) and its child started with stock's subagent_start payload."""

    def __init__(self, world: "SimpleNamespace", monkeypatch):
        import tools.delegate_tool as delegate_tool

        self.h, self.spawned = world, []
        monkeypatch.setattr(delegate_tool, "delegate_task", self)

    def __call__(self, **kw: Any) -> str:
        from agent.delegation_provider import DelegationRouteError

        parent = str(getattr(kw.get("parent_agent"), "session_id", "") or "")
        task = kw["tasks"][0]
        try:
            self.h.route(task, parent)
        except DelegationRouteError as exc:
            return json.dumps({"error": str(exc)})
        sid = "sa-0-%08x" % (len(self.spawned) + 1)
        self.spawned.append(task)
        self.h.start(parent, sid, task["goal"])
        return json.dumps({"status": "dispatched", "delegation_id": "d-%s" % sid, "subagent_ids": [sid]})
