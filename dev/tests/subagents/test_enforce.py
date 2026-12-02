"""Task 6: tool enforcement and orchestrator mode (REQ-002..004, REQ-011, REQ-013..015), driven
through Hermes' own hook dispatch (`sa_fakes.StockHooks`) in the order stock delegate_task uses:
the parent's pre_tool_call on delegate_task -> subagent_start -> the child's own tool calls."""

import json
import logging
import sys
import types

import pytest
from sa_fakes import StockHooks, route_staged

BOT = "bot-session"
EDIT = {"path": "README.md", "content": "x"}


def _agent(folder, name, body, **front):
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", "name: %s" % name, "description: %s agent" % name]
    lines += ["%s: %s" % (k, ", ".join(v) if isinstance(v, list) else v) for k, v in front.items()]
    (folder / ("%s.md" % name)).write_text("\n".join([*lines, "---", body, ""]), encoding="utf-8")


@pytest.fixture
def make(hermes, isolated_home, tmp_path, monkeypatch):
    """``make(mode)`` -> (enforcer, hooks): a fresh Enforcer wired into stock hook dispatch."""
    from subagents.enforce import CallerMap, Enforcer
    from subagents.registry import Registry

    agents = isolated_home / "agents"
    _agent(agents, "reader", "READER-BODY", tools=["read_file", "search_files"])
    _agent(agents, "nowrite", "NOWRITE-BODY", disallowedTools=["write_file"])
    _agent(agents, "leafy", "LEAF-BODY", tools=["read_file"])
    _agent(agents, "boss", "BOSS-BODY", tools=["read_file", "delegate_task"])
    project = tmp_path / "project"
    project.mkdir()
    registry = Registry(project, hermes_home=isolated_home, home=isolated_home.parent)

    def build(mode="balanced"):
        enforcer = Enforcer(registry, CallerMap(), mode)
        hooks = StockHooks(monkeypatch)
        for name in ("pre_tool_call", "pre_llm_call", "subagent_start"):
            hooks.add(name, getattr(enforcer, name))
        hooks.calls = enforcer.calls  # the staged calls stock routes (route_staged)
        return enforcer, hooks

    return build


def _spawn(hooks, parent, tasks, sids, turn="t1"):
    """delegate_task as stock runs it; returns the rewritten tasks and the child sessions."""
    directive = hooks.tool("delegate_task", {"tasks": tasks}, parent, turn)
    final = (directive.modified_args or {}).get("tasks", tasks)
    route_staged(hooks.calls, parent, turn, final)
    for task, sid in zip(final, sids):
        hooks.fire("subagent_start", parent_session_id=parent, parent_turn_id=turn, parent_subagent_id=None,
                    child_session_id="child-%s" % sid, child_subagent_id=sid, child_role=task.get("role") or "leaf",
                    child_goal=task["goal"])
    return final, ["child-%s" % sid for sid in sids]


def test_balanced_bot_edit_and_shell_blocked_with_a_delegate_hint(make):
    _, hooks = make("balanced")
    hooks.user_turn(BOT, "fix the README typo")

    for tool, args in (("write_file", EDIT), ("patch", EDIT), ("terminal", {"command": "ls"})):
        directive = hooks.tool(tool, args, BOT)
        assert directive.action == "block" and "delegate_task" in directive.message
    assert hooks.tool("delegate_task", {"tasks": [{"goal": "fix the typo"}]}, BOT).action is None


def test_balanced_bot_fourth_read_only_call_blocked_and_reset_next_turn(make):
    _, hooks = make("balanced")
    hooks.user_turn(BOT, "what does the README say?")

    verdicts = [hooks.tool("read_file", {"path": "README.md"}, BOT).action for _ in range(4)]

    assert verdicts == [None, None, None, "block"]
    hooks.user_turn(BOT, "and the changelog?", turn="t2")
    assert hooks.tool("search_files", {"pattern": "x"}, BOT, "t2").action is None


@pytest.mark.parametrize("tool", ["computer_use", "browser_exec", "mcp_github_create_issue", "some_new_tool"])
def test_balanced_bot_delegates_unclassified_tools(make, tool):
    """Astra review round 1 (enforce.py:185): a tool not known to be read-only or orchestration may mutate."""
    _, hooks = make("balanced")
    hooks.user_turn(BOT, "look around")

    directive = hooks.tool(tool, {}, BOT)

    assert directive.action == "block" and "delegate_task" in directive.message


@pytest.mark.parametrize("phrase", ["сделай сам: поправь README", "Do it yourself: fix the README typo"])
def test_do_it_yourself_lifts_the_restriction_for_one_task(make, phrase):
    _, hooks = make("balanced")
    hooks.user_turn(BOT, phrase)

    assert hooks.tool("write_file", EDIT, BOT).action is None
    assert hooks.tool("terminal", {"command": "make test"}, BOT).action is None
    hooks.user_turn(BOT, "now update the changelog", turn="t2")
    assert hooks.tool("write_file", EDIT, BOT, "t2").action == "block"


@pytest.mark.parametrize("mode, edit, read", [("strict", "block", "block"), ("balanced", "block", None),
                                              ("off", None, None)])
def test_modes_decide_the_bots_edit_and_read_verdicts(make, mode, edit, read):
    _, hooks = make(mode)
    hooks.user_turn(BOT, "look at a.txt")

    assert hooks.tool("write_file", EDIT, BOT).action == edit
    assert hooks.tool("read_file", {"path": "a.txt"}, BOT).action == read
    assert hooks.tool("delegate_task", {"tasks": [{"goal": "g"}]}, BOT).action is None


def test_unknown_mode_falls_back_to_balanced_with_a_warning(make, caplog):
    with caplog.at_level(logging.WARNING):
        _, hooks = make("loose")

    assert "loose" in caplog.text
    assert hooks.tool("write_file", EDIT, BOT).action == "block"


def test_restricted_child_is_blocked_while_siblings_keep_full_tools(make):
    _, hooks = make("balanced")
    hooks.user_turn(BOT, "review and fix")
    tasks = [{"goal": "read", "agent_type": "reader"}, {"goal": "no writes", "agent_type": "nowrite"},
             {"goal": "anything"}]
    _, (reader, nowrite, plain) = _spawn(hooks, BOT, tasks, ["sa-r", "sa-n", "sa-p"])

    assert hooks.tool("terminal", {"command": "ls"}, reader).action == "block"
    assert "reader" in hooks.tool("terminal", {"command": "ls"}, reader).message
    assert hooks.tool("read_file", {"path": "x"}, reader).action is None
    assert hooks.tool("write_file", EDIT, nowrite).action == "block"
    assert hooks.tool("terminal", {"command": "ls"}, nowrite).action is None
    assert [hooks.tool(t, EDIT, plain).action for t in ("write_file", "terminal", "patch")] == [None] * 3
    assert hooks.tool("write_file", EDIT, BOT).action == "block"


def test_typed_spawn_carries_the_definition_body_before_the_callers_context(make):
    _, hooks = make("off")

    final, _ = _spawn(hooks, BOT, [{"goal": "notes", "agent_type": "reader", "context": "ORIGINAL"}], ["sa-1"])

    assert final[0]["context"].startswith("READER-BODY")
    assert final[0]["context"].endswith("ORIGINAL")


def test_oversized_body_is_clipped_with_a_warning_naming_the_type(make, caplog):
    from subagents.enforce import BODY_LIMIT

    _, hooks = make("off")
    with caplog.at_level(logging.WARNING):
        final, _ = _spawn(hooks, BOT, [{"goal": "g", "agent_type": "reader", "context": "x" * 30000}], ["sa-2"])

    assert len(final[0]["context"]) == BODY_LIMIT == 24000
    assert "reader" in caplog.text


def test_unknown_or_untyped_spawn_is_left_to_the_provider(make):
    _, hooks = make("off")

    directive = hooks.tool("delegate_task", {"tasks": [{"goal": "g", "agent_type": "mb-reviwer"}, {"goal": "h"}]},
                           BOT)

    assert directive.action is None and directive.modified_args is None


def test_non_spawning_type_runs_as_leaf_and_cannot_delegate(make):
    enforcer, hooks = make("off")
    tasks = [{"goal": "plan a", "agent_type": "leafy", "role": "orchestrator"},
             {"goal": "plan b", "agent_type": "boss", "role": "orchestrator"}]

    final, (leaf, boss) = _spawn(hooks, BOT, tasks, ["sa-l", "sa-b"])

    assert [t["role"] for t in final] == ["leaf", "orchestrator"]
    assert hooks.tool("delegate_task", {"tasks": [{"goal": "sub"}]}, leaf).action == "block"
    assert hooks.tool("delegate_task", {"tasks": [{"goal": "sub"}]}, boss).action is None
    _, (grandchild,) = _spawn(hooks, boss, [{"goal": "sub", "agent_type": "reader"}], ["sa-g"], turn="b1")
    assert enforcer.callers.get(grandchild).depth == 2
    assert hooks.tool("terminal", {"command": "ls"}, grandchild).action == "block"


def _listing(names):
    return [{"type": "function", "function": {"name": n, "parameters": {}}} for n in names]


def test_tool_filter_hides_a_typed_childs_tools_and_keeps_the_bots_list_stable(make, monkeypatch):
    from subagents.toolfilter import CodeModeLink

    filters = []
    monkeypatch.setitem(sys.modules, "codemode", types.SimpleNamespace(register_tool_filter=filters.append))
    enforcer, hooks = make("balanced")
    link = CodeModeLink(enforcer.tool_filter)
    assert link.attach() is True and link.attach() is True and len(filters) == 1
    names = ["read_file", "search_files", "terminal", "write_file", "delegate_task"]
    hooks.user_turn(BOT, "review")
    _, (reader, plain) = _spawn(hooks, BOT, [{"goal": "r", "agent_type": "reader"}, {"goal": "p"}], ["sa-r", "sa-p"])

    def visible(session):
        return [t["function"]["name"] for t in filters[0](session_id=session, tools=_listing(names))]

    assert visible(reader) == ["read_file", "search_files"]
    assert visible(plain) == names
    before = json.dumps(filters[0](session_id=BOT, tools=_listing(names)))
    hooks.user_turn(BOT, "сделай сам", turn="t2")
    assert json.dumps(filters[0](session_id=BOT, tools=_listing(names))) == before


def test_without_codemodes_hook_no_filter_is_registered(make, monkeypatch):
    from subagents.toolfilter import CodeModeLink

    monkeypatch.setitem(sys.modules, "codemode", types.SimpleNamespace())
    enforcer, _ = make("balanced")

    assert CodeModeLink(enforcer.tool_filter).attach() is False


def test_typed_child_is_bound_even_when_stock_reports_another_turn_id(make):
    _, hooks = make("balanced")
    directive = hooks.tool("delegate_task", {"tasks": [{"goal": "r", "agent_type": "reader"}]}, BOT, "t1")
    route_staged(hooks.calls, BOT, "t1", directive.modified_args["tasks"])
    hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="", parent_subagent_id=None,
               child_session_id="child-sa-x", child_subagent_id="sa-x", child_role="leaf", child_goal="r")

    assert hooks.tool("terminal", {"command": "ls"}, "child-sa-x").action == "block"


def test_a_start_of_a_call_stock_never_routed_through_this_provider_binds_no_policy(make):
    _, hooks = make("balanced")
    hooks.tool("delegate_task", {"tasks": [{"goal": "r", "agent_type": "reader"}]}, BOT, "t1")  # staged, never routed
    hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t1", parent_subagent_id=None,
               child_session_id="child-sa-0-0000000a", child_subagent_id="sa-0-0000000a", child_role="leaf",
               child_goal="r")

    assert hooks.tool("read_file", {"path": "a"}, "child-sa-0-0000000a").action == "block"  # DENIED, not reader


def test_children_of_one_repeated_goal_bind_to_the_tasks_their_stock_ids_name(make):
    _, hooks = make("balanced")
    goal = "the same goal for every task of a best-of-N batch"
    tasks = [{"goal": goal, "agent_type": "reader"}, {"goal": goal}, {"goal": goal, "agent_type": "nowrite"}]
    route_staged(hooks.calls, BOT, "t1", hooks.tool("delegate_task", {"tasks": tasks}, BOT).modified_args["tasks"])
    for sid in ("sa-2-0000000c", "sa-0-0000000a", "sa-1-0000000b"):  # whatever order the starts arrive in
        hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t1", parent_subagent_id=None,
                   child_session_id="child-%s" % sid, child_subagent_id=sid, child_role="leaf", child_goal=goal)

    assert hooks.tool("terminal", {"command": "ls"}, "child-sa-0-0000000a").action == "block"
    assert hooks.tool("terminal", {"command": "ls"}, "child-sa-1-0000000b").action is None
    assert hooks.tool("write_file", EDIT, "child-sa-2-0000000c").action == "block"
    assert hooks.tool("terminal", {"command": "ls"}, "child-sa-2-0000000c").action is None


def test_typed_child_of_a_typed_agent_gets_only_tools_both_allow(make):
    _, hooks = make("balanced")
    _, (boss,) = _spawn(hooks, BOT, [{"goal": "lead", "agent_type": "boss"}], ["sa-boss"])
    _, (child,) = _spawn(hooks, boss, [{"goal": "edit", "agent_type": "nowrite"}], ["sa-nw"])

    assert [hooks.tool(t, a, child).action for t, a in (("terminal", {"command": "ls"}), ("write_file", EDIT),
                                                         ("read_file", {"path": "a"}))] == ["block", "block", None]


def test_turn_stock_stamped_as_a_notification_never_lifts(make):
    _, hooks = make("balanced")
    hooks.user_turn(BOT, "do it yourself", display_kind="process_complete")

    assert hooks.tool("write_file", EDIT, BOT).action == "block"


def test_spawn_with_an_invalid_agent_name_is_refused_and_records_nothing(make):
    _, hooks = make("balanced")
    directive = hooks.tool("delegate_task", {"tasks": [{"goal": "g", "agent_type": "reader", "name": "ev]il"}]}, BOT)
    hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t1", parent_subagent_id=None,
               child_session_id="child-sa-x", child_subagent_id="sa-x", child_role="leaf", child_goal="g")

    assert directive.action == "block" and "A-Za-z0-9_.-" in directive.message
    verdict = hooks.tool("terminal", {"command": "ls"}, "child-sa-x")  # no reader record was kept: the start
    assert verdict.action == "block" and "reader" not in verdict.message  # matches nothing, so it binds DENIED

