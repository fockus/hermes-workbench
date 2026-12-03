"""Seams fail closed (hardening G3, threat model D-D4): register() checks every private stock
helper the nested path calls (presence and parameter names) and treats a refused or foreign tool
registration as a refusal, so the stock loader keeps nothing of codemode: no tool, no prompt
section, no hooks. Everything goes through the stock loader (cm_stock.StockHermes)."""

import json
import logging

import pytest
from cm_stock import StockHermes

INFO = {"session_id": "cm-fc", "model": "m", "provider": "p", "platform": "cli"}


def codemode_left(hermes) -> dict:
    from tools.registry import registry

    entry = registry.get_entry("codemode")
    hooks = [name for name, callbacks in hermes.manager._hooks.items()
             for cb in callbacks if "codemode" in getattr(cb, "__module__", "") + repr(cb)]
    return {"tool": entry is not None and entry.toolset == "codemode",
            "sections": [s.content for s in hermes.manager.render_system_prompt_sections(INFO) if s.content],
            "hooks": hooks}


NOTHING = {"tool": False, "sections": [], "hooks": []}


@pytest.fixture
def load(monty, monkeypatch, caplog):
    loaded = []

    def run():
        with caplog.at_level(logging.WARNING):
            hermes = StockHermes(monkeypatch, "codemode")
        loaded.append(hermes)
        return hermes

    yield run
    for hermes in loaded:
        hermes.close()


def test_seams_a_missing_private_helper_registers_nothing(load, monkeypatch, caplog):
    import agent.tool_executor as te

    monkeypatch.delattr(te, "_run_agent_tool_execution_middleware")

    hermes = load()

    assert codemode_left(hermes) == NOTHING
    assert any("_run_agent_tool_execution_middleware" in r.getMessage() for r in caplog.records)


def test_seams_a_helper_with_an_incompatible_keyword_registers_nothing(load, monkeypatch, caplog):
    import agent.tool_executor as te

    def changed(agent, *, function_name, function_args, effective_task_id, tool_call_id, execute,
                scope_block=None, start_gate=None, authorization_gate=None):  # begin_execution renamed
        raise AssertionError("never called")

    monkeypatch.setattr(te, "_run_agent_tool_execution_middleware", changed)

    hermes = load()

    assert codemode_left(hermes) == NOTHING
    assert any("begin_execution" in r.getMessage() for r in caplog.records)


def test_seams_a_global_name_conflict_leaves_no_prompt_section_or_hooks(load, monkeypatch):
    from tools.registry import registry

    registry.register(name="codemode", toolset="cm-other", schema={"name": "codemode", "parameters": {}},
                      handler=lambda args, **kw: json.dumps({"other": True}))
    try:
        hermes = load()
        left = codemode_left(hermes)
        owner = registry.get_entry("codemode").toolset
    finally:
        registry.deregister("codemode")

    assert left == NOTHING and owner == "cm-other"
