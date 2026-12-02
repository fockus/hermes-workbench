"""SA-DEFER: the Tool Search bridge (stock tools/tool_search.py) under the orchestrator mode. tool_search and
tool_describe only read the catalog; tool_call ({"calls": [{name, arguments}]} or the legacy {name, arguments})
is judged by the tool it names, through the same stock hook dispatch as test_enforce.py."""

import pytest
from sa_fakes import StockHooks, route_staged

BOT = "bot-session"


def _call(name, arguments=None):
    return {"calls": [{"name": name, "arguments": arguments or {}}]}


@pytest.fixture
def make(hermes, isolated_home, tmp_path, monkeypatch):
    from subagents.enforce import CallerMap, Enforcer
    from subagents.registry import Registry

    agents = isolated_home / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "nowrite.md").write_text("---\nname: nowrite\ndescription: nowrite agent\ndisallowedTools: write_file\n"
                                       "---\nNOWRITE-BODY\n", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    registry = Registry(project, hermes_home=isolated_home, home=isolated_home.parent)

    def build(mode="balanced"):
        enforcer = Enforcer(registry, CallerMap(), mode)
        hooks = StockHooks(monkeypatch)
        for name in ("pre_tool_call", "pre_llm_call", "subagent_start"):
            hooks.add(name, getattr(enforcer, name))
        hooks.calls = enforcer.calls
        hooks.user_turn(BOT, "find last week's session about the release")
        return hooks

    return build


def test_balanced_discovery_tools_are_allowed_and_use_no_read_budget(make):
    hooks = make("balanced")

    verdicts = [hooks.tool(t, {"query": "session"}, BOT).action for t in ("tool_search", "tool_describe") * 3]
    reads = [hooks.tool("read_file", {"path": "a.txt"}, BOT).action for _ in range(3)]

    assert verdicts == [None] * 6
    assert reads == [None] * 3


def test_balanced_tool_call_of_a_read_only_tool_counts_as_one_read(make):
    from subagents.enforce import READ_HINT

    hooks = make("balanced")

    verdicts = [hooks.tool("tool_call", _call("session_search", {"query": "release"}), BOT).action
                for _ in range(3)]
    fourth = hooks.tool("tool_call", _call("session_search", {"query": "release"}), BOT)

    assert verdicts == [None] * 3
    assert fourth.action == "block" and fourth.message == READ_HINT % 3


def test_balanced_legacy_single_shape_is_judged_by_its_inner_tool(make):
    hooks = make("balanced")

    assert hooks.tool("tool_call", {"name": "session_search", "arguments": {"query": "x"}}, BOT).action is None
    assert hooks.tool("tool_call", {"name": "write_file", "arguments": "{}"}, BOT).action == "block"


def test_balanced_tool_call_of_a_mutating_tool_is_refused_naming_it(make):
    from subagents.enforce import DELEGATE_HINT

    hooks = make("balanced")

    directive = hooks.tool("tool_call", _call("write_file", {"path": "a", "content": "x"}), BOT)

    assert directive.action == "block" and directive.message == DELEGATE_HINT % ("balanced", "write_file")


@pytest.mark.parametrize("args", [{}, {"calls": []}, {"calls": [{"arguments": {}}]}, {"calls": [{"name": 7}]},
                                  {"calls": "not json"}, {"name": "  "}, {"calls": {"arguments": {}}},
                                  {"calls": [{"name": "session_search", "arguments": "not json"}]},
                                  {"calls": [{"name": "session_search"}, {"name": "write_file"}]}])
def test_balanced_tool_call_without_a_clean_inner_name_is_refused(make, args):
    hooks = make("balanced")

    assert hooks.tool("tool_call", args, BOT).action == "block"


def test_strict_still_refuses_discovery_and_deferred_reads(make):
    hooks = make("strict")

    for tool, args in (("tool_search", {"query": "x"}), ("tool_describe", {"names": ["session_search"]}),
                       ("tool_call", _call("session_search"))):
        assert hooks.tool(tool, args, BOT).action == "block"


def test_off_mode_leaves_every_bridge_call_alone(make):
    hooks = make("off")

    assert hooks.tool("tool_call", _call("write_file"), BOT).action is None
    assert hooks.tool("tool_call", {}, BOT).action is None


def _child(hooks, agent_type, session="child-x"):
    directive = hooks.tool("delegate_task", {"tasks": [{"goal": "look", "agent_type": agent_type}]}, BOT)
    final = (directive.modified_args or {}).get("tasks")
    route_staged(hooks.calls, BOT, "t1", final)
    hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t1", parent_subagent_id=None,
               child_session_id=session, child_subagent_id="sa-" + session, child_role="leaf", child_goal="look")


def test_typed_explore_child_is_judged_on_the_inner_tool(make):
    hooks = make("balanced")
    _child(hooks, "Explore")

    assert hooks.tool("tool_call", _call("read_file", {"path": "a.txt"}), "child-x").action is None
    refused = hooks.tool("tool_call", _call("terminal", {"command": "ls"}), "child-x")
    assert refused.action == "block" and "terminal" in refused.message


@pytest.mark.parametrize("empty", ["", "   "])
def test_balanced_tool_call_with_empty_string_arguments_is_read_as_no_arguments(make, empty):
    hooks = make("balanced")

    directive = hooks.tool("tool_call", {"calls": [{"name": "session_search", "arguments": empty}]}, BOT)

    assert directive.action is None


def test_tool_call_of_delegate_task_is_refused_since_the_spawn_would_not_be_staged(make):
    hooks = make("balanced")

    directive = hooks.tool("tool_call", _call("delegate_task", {"goal": "look"}), BOT)

    assert directive.action == "block" and "delegate_task directly" in directive.message


def test_refused_batch_gives_back_the_reads_its_earlier_entries_counted(make):
    hooks = make("balanced")
    batch = {"calls": [{"name": "session_search", "arguments": {}}, {"name": "write_file", "arguments": {}}]}

    refused = hooks.tool("tool_call", batch, BOT)
    reads = [hooks.tool("read_file", {"path": "a.txt"}, BOT).action for _ in range(3)]

    assert refused.action == "block"
    assert reads == [None] * 3


def test_local_batch_of_reads_is_refused_and_uses_no_read_budget(make):
    hooks = make("balanced")
    batch = {"calls": [{"name": "session_search", "arguments": {"query": q}} for q in ("a", "b", "c")]}

    refused = hooks.tool("tool_call", batch, BOT)
    reads = [hooks.tool("tool_call", _call("session_search", {"query": "a"}), BOT).action for _ in range(3)]

    assert refused.action == "block" and "separate" in refused.message
    assert reads == [None] * 3


def test_off_mode_passes_a_wrapped_delegate_task_on_to_stock(make):
    hooks = make("off")

    assert hooks.tool("tool_call", _call("delegate_task", {"action": "status"}), BOT).action is None


def test_strict_judges_the_wrapper_itself_not_its_inner_tool(make):
    hooks = make("strict")

    assert hooks.tool("tool_call", _call("memory", {"action": "read"}), BOT).action == "block"


@pytest.mark.parametrize("args", [{"calls": []}, {}, {"calls": "not json"}])
def test_typed_child_malformed_tool_call_is_refused_even_when_tool_call_is_allowed(make, args):
    hooks = make("balanced")
    _child(hooks, "nowrite")

    assert hooks.tool("tool_call", args, "child-x").action == "block"
