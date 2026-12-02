"""Seams of hermes-subagents (design.md § Contract) checked against the installed Hermes, plus the
REQ-033 registration rule: a changed seam turns the plugin's extensions off with a warning and
leaves stock delegate_task alone."""

import inspect
import logging
import os
from pathlib import Path

import pytest
from sa_fakes import FakeContext, FakeDelegateRunner, fake_provider, temp_kanban

CONTEXT_METHODS = ("register_delegation_provider", "register_hook", "register_tool", "register_command",
                   "register_cli_command")
DELEGATE_PARAMETERS = ("goal", "context", "tasks", "role", "background", "output_schema", "action",
                       "subagent_id", "message", "parent_agent")
ACTIONS = ("spawn", "continue", "steer", "stop")
HOOKS = ("pre_tool_call", "pre_llm_call", "post_compaction", "subagent_start", "subagent_stop",
         "kanban_task_completed", "on_kanban_worker_stale_claim")
KANBAN = ("create_task", "list_tasks", "claim_task", "heartbeat_claim", "complete_task", "link_tasks",
          "add_comment", "block_task", "reopen_review_task", "reclaim_task")


def test_installed_hermes_has_every_seam_the_plugin_needs(hermes):
    from subagents import seams

    assert seams.missing_seams(FakeContext()) == []


def test_plugin_context_offers_the_registration_methods(hermes):
    from hermes_cli.plugins_context import PluginContext
    from subagents import seams

    assert all(callable(getattr(PluginContext, name, None)) for name in CONTEXT_METHODS)
    assert seams.missing_seams(object()) == ["PluginContext.%s" % name for name in CONTEXT_METHODS]


def test_delegation_provider_routes_a_declared_parameter_through_route_task(hermes):
    from agent.delegation_provider import RESERVED_TASK_PARAMETERS, ROUTE_KEYS, DelegationProvider
    from tools.delegate_tool_routes import resolve_task_routes

    assert {"model", "provider", "reasoning_effort"} <= ROUTE_KEYS
    assert not {"agent_type", "name"} & RESERVED_TASK_PARAMETERS
    assert {"route_task", "name"} <= DelegationProvider.__abstractmethods__
    provider = fake_provider({}, {"agent_type": {"type": "string"}})
    assert list(inspect.signature(provider.task_parameters).parameters) == ["config"]
    assert list(inspect.signature(provider.route_task).parameters) == ["task", "config"]
    from agent import delegation_registry

    delegation_registry._registry.register(provider)
    try:
        routes, err = resolve_task_routes([{"goal": "g", "context": "c", "agent_type": "Explore"}],
                                          {"backend": "fake"}, parent_agent=None)
    finally:
        delegation_registry._registry.restore_registration("fake", provider, None)
    assert err is None and not routes[0].error
    assert provider.seen == {"goal": "g", "context": "c", "index": 0, "agent_type": "Explore"}


def test_configured_backend_reads_delegation_backend(hermes):
    from agent.delegation_registry import configured_backend

    assert configured_backend({"backend": "Subagents"}) == "subagents"
    assert configured_backend({}) == "default"


def test_delegate_task_takes_the_spawn_control_and_schema_parameters(hermes):
    from tools.delegate_tool import DELEGATE_TASK_SCHEMA, delegate_task

    assert set(DELEGATE_PARAMETERS) <= set(inspect.signature(delegate_task).parameters)
    assert set(ACTIONS) <= set(DELEGATE_TASK_SCHEMA["parameters"]["properties"]["action"]["enum"])
    assert "output_schema" in DELEGATE_TASK_SCHEMA["parameters"]["properties"]["tasks"]["items"]["properties"]


def test_async_completion_queue_carries_a_delegation_event(hermes):
    from tools.process_registry import process_registry

    event = {"type": "async_delegation", "delegation_id": "d-seam", "status": "completed", "summary": "s"}
    process_registry.completion_queue.put(event)
    assert process_registry.completion_queue.get_nowait() == event


def test_plugin_hooks_are_valid_hermes_hooks(hermes):
    from hermes_cli.plugins import VALID_HOOKS

    assert set(HOOKS) <= VALID_HOOKS


def test_kanban_api_round_trip_on_a_temporary_board(hermes, isolated_home):
    from hermes_cli import kanban_db as kb

    assert all(list(inspect.signature(getattr(kb, name)).parameters)[0] == "conn" for name in KANBAN)
    conn, path = temp_kanban()
    assert isolated_home in path.parents
    lead = kb.create_task(conn, title="lead", assignee="team:seam")
    task = kb.create_task(conn, title="card", assignee="team:seam")
    assert kb.link_tasks(conn, lead, task) is True
    assert kb.claim_task(conn, lead, ttl_seconds=60, claimer="seam") is not None
    assert kb.heartbeat_claim(conn, lead, ttl_seconds=60, claimer="seam") is True
    kb.add_comment(conn, lead, "seam", "a comment")
    assert kb.complete_task(conn, lead, summary="done") is True
    assert {t.id: t.status for t in kb.list_tasks(conn, assignee="team:seam")}[lead] == "done"
    assert kb.claim_task(conn, task, ttl_seconds=60, claimer="seam") is not None
    assert kb.block_task(conn, task, reason="needs input") is True
    assert callable(kb.reopen_review_task) and callable(kb.reclaim_task)


def test_temporary_home_hides_the_real_hermes(isolated_home):
    from hermes_constants import get_hermes_home

    assert get_hermes_home() == isolated_home
    assert Path(os.path.expanduser("~")) == isolated_home.parent


def test_register_with_intact_seams_warns_nothing(hermes, caplog):
    import subagents

    with caplog.at_level(logging.WARNING):
        subagents.register(FakeContext())
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def _drop_subagent_id(monkeypatch):
    import tools.delegate_tool as dt

    def delegate_task(goal=None, context=None, tasks=None, role=None, background=None, output_schema=None,
                      action=None, message=None, parent_agent=None):
        return "{}"

    monkeypatch.setattr(dt, "delegate_task", delegate_task)
    return "delegate_task.subagent_id"


def _change_route_task(monkeypatch):
    from agent.delegation_provider import DelegationProvider

    monkeypatch.setattr(DelegationProvider, "route_task", lambda self, task: {})
    return "DelegationProvider.route_task"


def _drop_reopen_review_task(monkeypatch):
    from hermes_cli import kanban_db

    monkeypatch.delattr(kanban_db, "reopen_review_task")
    return "kanban_db.reopen_review_task"


@pytest.mark.parametrize("change", [_drop_subagent_id, _change_route_task, _drop_reopen_review_task])
def test_register_after_a_seam_change_registers_only_a_warning(hermes, monkeypatch, caplog, change):
    import subagents

    seam = change(monkeypatch)
    ctx = FakeContext()
    with caplog.at_level(logging.WARNING):
        subagents.register(ctx)
    assert ctx.registrations == 0 and "delegate_task" not in ctx.tools
    warned = " ".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)
    assert seam in warned and "stock delegate_task" in warned


def test_fake_delegate_runner_records_deliveries(hermes, monkeypatch):
    import tools.delegate_tool as dt

    runner = FakeDelegateRunner(monkeypatch)
    dt.delegate_task(action="steer", subagent_id="sa-1", message="more")
    assert runner.to("sa-1") == [{"action": "steer", "subagent_id": "sa-1", "message": "more"}]


def test_private_stock_surfaces_the_plugin_reads_match_the_installed_hermes(hermes):
    from subagents import seams

    assert seams.private_drift() == []


def test_drift_of_a_private_stock_surface_only_warns_and_keeps_the_plugin(hermes, monkeypatch, caplog):
    import agent.subagent_lifecycle as lifecycle
    import subagents
    import tools.delegate_tool as dt
    from subagents import seams

    def _build_child_agent(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dt, "_build_child_agent", _build_child_agent)
    monkeypatch.delattr(lifecycle, "get_active_subagent_parent")
    ctx = FakeContext()
    with caplog.at_level(logging.WARNING):
        subagents.register(ctx)

    drift = seams.private_drift()
    assert any("_current_turn_id" in d for d in drift) and any("get_active_subagent_parent" in d for d in drift)
    assert ctx.registrations > 0 and "_current_turn_id" in caplog.text
