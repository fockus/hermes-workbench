"""Phase 2 wiring (spec Task 13; REQ-001, REQ-033): register(ctx) adds the team gates, /team, the owner contract
and the lead's claim renewal after every phase 1 part; a changed Hermes seam still registers nothing but a warning,
and the renewal thread stops when the plugin unloads."""

import logging
import threading

import pytest
from sa_fakes import FakeContext

RENEWAL = "subagents-team-claims"
DELEGATION_WORDS = ("delegat", "spawn", "subagent")


class UnloadContext(FakeContext):
    """The recording context plus stock's ``on_unload`` (hermes_cli/plugins_context.py:225)."""

    def __init__(self, settings=None):
        super().__init__(settings)
        self.unloads = []

    def on_unload(self, callback):
        self.unloads.append(callback)

    def unload(self):
        for callback in self.unloads:
            callback()


def _renewals():
    return [t for t in threading.enumerate() if t.name == RENEWAL]


@pytest.fixture
def load(hermes):
    """register(ctx) into a fresh UnloadContext; every renewal thread a test started is stopped at its end."""
    loaded = []

    def _load(settings=None):
        import subagents

        ctx = UnloadContext(settings)
        subagents.register(ctx)
        loaded.append(ctx)
        return ctx

    yield _load
    for ctx in loaded:
        ctx.unload()


def test_register_wires_the_team_gates_with_one_delegation_path(load):
    before = len(_renewals())
    ctx = load()

    assert [getattr(p, "name", None) for p in ctx.providers] == ["subagents"]
    assert {"kanban_task_completed", "kanban_task_claimed", "subagent_stop", "pre_llm_call"} <= set(ctx.hooks)
    assert "team" in ctx.commands and {"agents", "subagents"} <= set(ctx.commands)
    assert set(ctx.tools) == {"send_message"}
    assert not [n for n in ctx.tools if any(w in n.lower() for w in DELEGATION_WORDS)]
    assert len(_renewals()) == before + 1


def test_unload_stops_the_claim_renewal_thread(load):
    before = set(_renewals())
    ctx = load()
    started = [t for t in _renewals() if t not in before]

    ctx.unload()
    for thread in started:
        thread.join(timeout=5)

    assert started and not any(t.is_alive() for t in started)


def test_register_with_a_changed_delegate_task_registers_no_team(load, monkeypatch, caplog):
    import tools.delegate_tool as delegate_tool

    monkeypatch.setattr(delegate_tool, "delegate_task", lambda goal=None, tasks=None, parent_agent=None: "{}")
    before = len(_renewals())
    with caplog.at_level(logging.WARNING):
        ctx = load()

    assert ctx.registrations == 0 and "team" not in ctx.commands
    assert len(_renewals()) == before
    assert "delegate_task.subagent_id" in caplog.text


@pytest.mark.parametrize("gone", ["get_task", "_terminate_reclaimed_worker"])  # every card; a review move's reclaim
def test_register_with_a_removed_kanban_function_registers_no_team(load, monkeypatch, caplog, gone):
    import hermes_cli.kanban_db as kanban_db

    monkeypatch.delattr(kanban_db, gone)
    before = len(_renewals())
    with caplog.at_level(logging.WARNING):
        ctx = load()

    assert ctx.registrations == 0 and ctx.unloads == []
    assert len(_renewals()) == before
    assert "kanban_db.%s" % gone in caplog.text


def test_team_gates_install_failure_is_one_warning_naming_what_it_registered(load, monkeypatch, caplog):
    from subagents import team_gates

    def install(ctx):
        ctx.register_hook("kanban_task_completed", lambda **_: None)
        raise RuntimeError("gates exploded")

    monkeypatch.setattr(team_gates, "install", install)
    with caplog.at_level(logging.WARNING, logger="subagents"):
        ctx = load()

    warned = [r.getMessage() for r in caplog.records if "gates exploded" in r.getMessage()]
    assert len(warned) == 1 and "register_hook kanban_task_completed" in warned[0]
    assert "team" not in ctx.commands and [p.name for p in ctx.providers] == ["subagents"]


def _first_session(ctx):
    for callback in ctx.hooks["on_session_start"]:
        callback(session_id="s1", platform="cli")


def test_a_backend_other_than_subagents_warns_once_to_run_setup(load, isolated_home, caplog):
    with caplog.at_level(logging.WARNING, logger="subagents"):
        ctx = load()
        _first_session(ctx)
        _first_session(ctx)
    assert caplog.text.count("hermes subagents setup") == 1

    caplog.clear()
    (isolated_home / "config.yaml").write_text("delegation:\n  backend: subagents\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="subagents"):
        _first_session(load())
    assert "hermes subagents setup" not in caplog.text


def test_render_soul_brick_is_re_exported_from_the_package():
    import subagents
    import subagents.orchestrator as orchestrator

    assert getattr(subagents, "render_soul_brick") is orchestrator.render_soul_brick
