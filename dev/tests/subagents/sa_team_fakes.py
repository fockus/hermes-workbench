"""Shared team fixtures and helpers for the team board, review and lock tests (Task 10; REQ-023, REQ-024, REQ-028,
REQ-029).

The real plugin is registered into a recording context (contract harness) on a temporary HERMES_HOME, kanban.db and
workspace; stock delegate_task is the only boundary replaced. File locks and COORDINATION.md claims go through the
Memory Bank skill's own mb-lock.sh and mb-coord.sh, run against the workspace's temporary bank."""

import sys
import types

import pytest
from sa_contract_harness import make_env, product_loader
from sa_contract_stock import DelegateRecorder, spawn

MAIN = "main"
CREW = ("ann", "bob", "cid")


@pytest.fixture
def team_env(tmp_path, monkeypatch):
    """A fresh process (limiter, team state), the plugin loaded, three named teammates spawned by the lead."""
    monkeypatch.setitem(sys.modules, "subagents._process", types.ModuleType("subagents._process"))
    env = make_env(tmp_path, monkeypatch)
    recorder = DelegateRecorder(monkeypatch)
    surface = product_loader(env, "TEST")()
    kids = {n: spawn(surface, "TEST", MAIN, "teammate %s" % n, "sa-%s" % n, name=n) for n in CREW}
    from subagents import team

    return types.SimpleNamespace(env=env, rec=recorder, s=surface, kids=kids, team=team)


def _task(title, deps=(), files=()):
    return {"title": title, "verify": "true", "depends_on": list(deps), "files": list(files)}


def _kb():
    import hermes_cli.kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    return kb, connect()


def _finish(task_id):
    kb, conn = _kb()
    kb.complete_task(conn, task_id, summary="done", fire_lifecycle_hook=False)


def _title(task_id):
    kb, conn = _kb()
    return kb.get_task(conn, task_id).title


def _guard(team_env):
    from subagents.team_files import FileGuard, skill_scripts

    team_env.env.bank.mkdir(exist_ok=True)
    return FileGuard(skill_scripts(), team_env.env.bank, team_env.env.project.resolve())


def _held(team_env):
    return team_env.team._state().held


def _in_review(team_env, team_id, teammate):
    task_id = team_env.team.claim_next(team_id, teammate)
    kb, conn = _kb()
    assert kb.request_review(conn, task_id, summary="ready for review", force=True)
    return task_id
