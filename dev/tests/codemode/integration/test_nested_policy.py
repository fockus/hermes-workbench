"""Nested calls keep the calling agent's per-turn policy and identity (Astra review round 1; the
deferred-argument and allowance cases moved to test_nested_dispatch.py, on real agents).

Real stock plugin load, registry, ``handle_function_call``, tool_search validation and guardrail
controller; the last test drives a real AIAgent turn with a mocked model client. Tool handlers are
recorders on registry entries; observers are plugin hooks.
"""

import json
import time

import pytest
from cm_stock import StockHermes, agent_turn, model_call, tool_results


@pytest.fixture
def hermes(monty, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    stock = StockHermes(monkeypatch, "codemode")
    yield stock
    stock.close()


def record(monkeypatch, name: str, ran: list, fn=lambda a: {"ok": True}) -> None:
    from tools.registry import registry

    entry = registry.get_entry(name)
    monkeypatch.setattr(entry, "handler", lambda args, **kw: ran.append(dict(args)) or json.dumps(fn(args)))
    monkeypatch.setattr(entry, "is_async", False)


def guardrails(searches: int):
    from agent.tool_guardrails import LoopCapConfig, ToolCallGuardrailConfig, ToolCallGuardrailController

    return ToolCallGuardrailController(ToolCallGuardrailConfig(loop_caps=LoopCapConfig(max_web_searches=searches)))


TRY_EACH = '''
out = []
for arg in %r:
    try:
        r = await tools.%s(%s=arg)
        out.append("ran")
    except Exception as e:
        out.append("refused: " + str(e))
out
'''


def test_an_agent_turn_reports_each_nested_call_with_the_outer_identity_and_one_allowance(hermes, monkeypatch,
                                                                                         tmp_path):
    ran, events, pres = [], [], []
    record(monkeypatch, "web_search", ran)
    hermes.add_hook("post_tool_call", lambda **kw: events.append(kw))
    hermes.add_hook("pre_tool_call", lambda **kw: pres.append(kw))
    code = TRY_EACH % (["b", "c", "d"], "web_search", "query")

    _, turn = agent_turn(tmp_path / "agent-home", ["web", "codemode"],
                         [[model_call("call-direct", "web_search", {"query": "a"})],
                          [model_call("call-code", "codemode", {"code": code})]],
                         prepare=lambda agent: setattr(agent, "_tool_guardrails", guardrails(3)))

    verdicts = json.loads(json.loads(tool_results(turn)[1])["result_json"])
    by_name = [(e["tool_name"], (e.get("args") or {}).get("query"), e.get("status")) for e in events]
    wrapper = next(e for e in events if e["tool_name"] == "codemode")
    nested = [e for e in events if e["tool_name"] == "web_search" and e["args"]["query"] != "a"]
    assert [a["query"] for a in ran] == ["a", "b", "c"] and verdicts[:2] == ["ran", "ran"]
    assert verdicts[2].startswith("refused")
    assert by_name == [("web_search", "a", "ok"), ("web_search", "b", "ok"), ("web_search", "c", "ok"),
                       ("web_search", "d", "blocked"), ("codemode", None, "ok")]
    assert all(e["turn_id"] and e["turn_id"] == wrapper["turn_id"] for e in nested)
    assert all(e["api_request_id"] and e["api_request_id"] == wrapper["api_request_id"] for e in nested)
    assert len({e["tool_call_id"] for e in events}) == len(events)
    # stock order: the pre-hook runs for every nested call, the one the guardrail then refuses too
    assert [p["turn_id"] for p in pres if p["tool_name"] == "web_search"][1:] == [wrapper["turn_id"]] * 3


def test_a_script_longer_than_hermess_generic_tool_deadline_is_not_cut_at_the_agent_boundary(hermes, monkeypatch,
                                                                                          tmp_path):
    ran: list = []
    record(monkeypatch, "web_search", ran, fn=lambda a: time.sleep(0.7) or {"ok": True})
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "1")  # Hermes's generic deadline, shortened
    # each nested call stays within that per-call bound, the script as a whole does not
    code = "for q in ['a', 'b']:\n    r = await tools.web_search(query=q)\nr['ok']"

    _, turn = agent_turn(tmp_path / "agent-home", ["web", "codemode"],
                         [[model_call("call-code", "codemode", {"code": code})]])

    result = tool_results(turn)[0]
    assert "result_json" in result, result
    assert json.loads(json.loads(result)["result_json"]) is True and len(ran) == 2


def test_the_stock_registry_resolves_codemodes_deadline_floor_from_its_script(hermes):
    """minor test_nested_policy.py:114: the floor itself, as stock's executor reads it, for the
    default limit and for a 900-second pragma (a constant floor would pass a timing test)."""
    import importlib

    from agent.tool_executor_deadline import _DECLARED_DEADLINE_GRACE_S, declared_deadline_floor

    NESTED_WAIT_SECONDS = importlib.import_module(hermes.module().__name__ + ".limits").NESTED_WAIT_SECONDS

    default = declared_deadline_floor("codemode", {"code": "1"})
    longest = declared_deadline_floor("codemode", {"code": "# codemode: seconds=900\n1"})

    assert default == 300 + NESTED_WAIT_SECONDS + _DECLARED_DEADLINE_GRACE_S
    assert longest == 900 + NESTED_WAIT_SECONDS + _DECLARED_DEADLINE_GRACE_S


def test_a_nested_delegation_longer_than_the_generic_deadline_is_not_abandoned(hermes, monkeypatch, tmp_path):
    """D1 Astra r1 #3: stock exempts delegate_task from the generic sequential deadline (its children
    supervise their own liveness), so a script waiting on a long delegation gets its result."""
    delegated: list = []
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "1")  # Hermes's generic deadline, shortened

    def prepare(agent):
        agent._dispatch_delegate_task = lambda args: (delegated.append(args), time.sleep(1.6),
                                                      json.dumps({"results": ["done"]}))[-1]

    code = "d = await tools.delegate_task(tasks=[{'goal': 'review'}])\nd['results']"
    _, turn = agent_turn(tmp_path / "agent-home", ["delegation", "codemode"],
                         [[model_call("call-code", "codemode", {"code": code})]], prepare=prepare)

    result = json.loads(tool_results(turn)[0])
    assert result.get("result_json") and json.loads(result["result_json"]) == ["done"], result
    assert len(delegated) == 1


def test_a_script_that_delegates_gets_stocks_unbounded_outer_deadline(hermes):
    """The outer codemode call must not abandon the delegation batch either: a script that names
    delegate_task declares stock's longest safe wait, any other script its sandbox-time floor."""
    from agent.deadline import MAX_SAFE_TIMEOUT_S
    from agent.tool_executor_deadline import declared_deadline_floor

    delegating = declared_deadline_floor("codemode", {"code": "await tools.delegate_task(goal='g')"})
    plain = declared_deadline_floor("codemode", {"code": "await tools.web_search(query='q')"})

    assert delegating >= MAX_SAFE_TIMEOUT_S
    assert plain < 3600


def test_a_delegation_alias_saved_in_an_earlier_snippet_keeps_the_delegation_floor(hermes, monkeypatch, tmp_path):
    """D2 Astra r1 #2: ``review = tools.delegate_task`` in one snippet, ``await review(...)`` in the
    next: the second snippet never names delegate_task, yet it may start a delegation batch."""
    from agent.deadline import MAX_SAFE_TIMEOUT_S

    floors, delegated = [], []
    entry = hermes.tool_entry()
    declared = entry.deadline_floor
    monkeypatch.setattr(entry, "deadline_floor", lambda args: floors.append(declared(args)) or floors[-1])

    def prepare(agent):
        agent._dispatch_delegate_task = lambda args: delegated.append(args) or json.dumps({"results": ["done"]})

    _, turn = agent_turn(tmp_path / "agent-home", ["delegation", "codemode"],
                         [[model_call("c1", "codemode", {"code": "review = tools.delegate_task\n1"})],
                          [model_call("c2", "codemode", {"code": "(await review(tasks=[{'goal': 'g'}]))['results']"})]],
                         prepare=prepare)

    assert json.loads(json.loads(tool_results(turn)[1])["result_json"]) == ["done"] and len(delegated) == 1
    assert len(floors) == 2 and min(floors) >= MAX_SAFE_TIMEOUT_S


def test_the_outer_floor_covers_the_longest_transport_timeout_the_session_can_wait_on(hermes, monkeypatch, tmp_path):
    """D2 Astra r2 #4 / judge: a 5 s pragma script awaiting an MCP tool configured for 600 s must not
    have its codemode call cut by the agent first (a retry could submit the export twice). Stock tool
    search is left on, so the MCP tool is deferred (reached through tool_call, not valid_tool_names)."""
    from tools.registry import registry

    floors, ran = [], []
    entry = hermes.tool_entry()
    declared = entry.deadline_floor
    monkeypatch.setattr(entry, "deadline_floor", lambda args: floors.append(declared(args)) or floors[-1])
    schema = {"name": "mcp_cmfloor_export", "description": "Export.", "parameters": {"type": "object",
                                                                                   "properties": {}}}
    registry.register(name="mcp_cmfloor_export", toolset="mcp-cmfloor", schema=schema, description="Export.",
                      handler=lambda args, **kw: ran.append(args) or json.dumps({"ok": True}),
                      execution_timeout=600.0)
    try:
        agent, turn = agent_turn(tmp_path / "agent-home", ["codemode", "mcp-cmfloor"], [[model_call("c1", "codemode", {
            "code": "# codemode: seconds=5\nawait mcp.cmfloor.export()\n1"})]])
    finally:
        registry.deregister("mcp_cmfloor_export")

    assert "mcp_cmfloor_export" not in agent.valid_tool_names  # deferred behind tool search
    assert len(ran) == 1, tool_results(turn)
    assert floors == [5 + 600.0]
