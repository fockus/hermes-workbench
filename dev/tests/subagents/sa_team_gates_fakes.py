"""Shared fixture of the team gate tests (Task 11; REQ-025, REQ-026, REQ-027, REQ-030): the team fixture of Task 10
with ``team_gates.install`` called on the same recording context, and a fake ``heartbeat.api`` that records the owner
contracts registered with it (kanban-heartbeat phase 2 is not built)."""

import sys
import types

import pytest
import sa_team_fakes
from sa_team_fakes import _kb

team_env = sa_team_fakes.team_env


@pytest.fixture
def gates_env(team_env, monkeypatch):
    owners = []
    heartbeat_api = types.ModuleType("heartbeat.api")
    heartbeat_api.register_owner = lambda lane_match, contract: owners.append((lane_match, contract))
    monkeypatch.setitem(sys.modules, "heartbeat.api", heartbeat_api)
    from subagents import team_gates

    live(team_env, monkeypatch)
    uninstall(team_env.s.ctx, team_gates.Gates)
    team_env.gates = team_gates.install(team_env.s.ctx, renew_every=0)
    team_env.owners = owners
    return team_env


def uninstall(ctx, gates_type):
    """``register`` already installed the gates (SA2-WIRE): stop their renewal and drop their hooks, so the gates under
    test are the only ones and none renews in the background."""
    for hooks in ctx.hooks.values():
        for hook in [h for h in hooks if isinstance(getattr(h, "__self__", None), gates_type)]:
            hook.__self__.close()
            hooks.remove(hook)


def live(env, monkeypatch):
    """The teammates run in this process: stock's live subagent registry knows them (the renewal checks it)."""
    import tools.delegate_tool_registry as registry

    for kid in env.kids.values():
        monkeypatch.setitem(registry._active_subagents, kid.sid, {"subagent_id": kid.sid})


def _done(env, task_id):
    """The lead side completes the card for its teammate; stock then fires ``kanban_task_completed``."""
    kb, conn = _kb()
    card = kb.get_task(conn, task_id)
    kb.complete_task(conn, task_id, summary="done", fire_lifecycle_hook=False)
    env.s.fire("kanban_task_completed", task_id=task_id, board=None, assignee=card.assignee, run_id=None,
               profile_name="default", summary="done")
    return kb.get_task(conn, task_id)


def _gtask(title, verify="true", deps=(), files=()):
    return {"title": title, "verify": verify, "depends_on": list(deps), "files": list(files)}


def _texts(env, name):
    return [str(c.get("message")) for c in env.rec.to(env.kids[name].sid)]
