"""Astra review round 1 (track A): Bash scopes of every scoped spawner hold for its descendants (callers.py:95);
agent definitions are read with the safe YAML parser, an empty tool list grants nothing, malformed permissions are
rejected (registry.py:151). Driven through stock hook dispatch like test_enforce.py."""

import logging

import pytest
from sa_fakes import StockHooks, route_staged

BOT = "bot-session"


def _agent(folder, name, body, **front):
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", "name: %s" % name, "description: %s agent" % name]
    lines += ["%s: %s" % (k, ", ".join(v) if isinstance(v, list) else v) for k, v in front.items()]
    (folder / ("%s.md" % name)).write_text("\n".join([*lines, "---", body, ""]), encoding="utf-8")


@pytest.fixture
def make(hermes, isolated_home, tmp_path, monkeypatch):
    from subagents.enforce import CallerMap, Enforcer
    from subagents.registry import Registry

    project = tmp_path / "project"
    project.mkdir()
    registry = Registry(project, hermes_home=isolated_home, home=isolated_home.parent,
                        skills_root=tmp_path / "no-skills")

    def build(mode="balanced"):
        enforcer = Enforcer(registry, CallerMap(), mode)
        hooks = StockHooks(monkeypatch)
        for name in ("pre_tool_call", "pre_llm_call", "subagent_start"):
            hooks.add(name, getattr(enforcer, name))
        hooks.calls = enforcer.calls  # the staged calls stock routes (route_staged)
        return enforcer, hooks

    return build


def _spawn(hooks, parent, tasks, sids, turn="t1"):
    directive = hooks.tool("delegate_task", {"tasks": tasks}, parent, turn)
    final = (directive.modified_args or {}).get("tasks", tasks)
    route_staged(hooks.calls, parent, turn, final)
    for task, sid in zip(final, sids):
        hooks.fire("subagent_start", parent_session_id=parent, parent_turn_id=turn, parent_subagent_id=None,
                   child_session_id="child-%s" % sid, child_subagent_id=sid, child_role="leaf",
                   child_goal=task["goal"])
    return final, ["child-%s" % sid for sid in sids]


def _stock_id(n):
    return "sa-0-%08x" % n


def test_a_scoped_child_of_a_scoped_spawner_must_satisfy_both_scopes(make, isolated_home):
    _agent(isolated_home / "agents", "gitter", "G", tools=["Read", "Bash(git status:*)", "Bash(git diff:*)", "Task"])
    _agent(isolated_home / "agents", "differ", "D", tools=["Read", "Bash(git diff:*)", "Bash(ls:*)", "Task"])
    _, hooks = make("balanced")
    _, (git,) = _spawn(hooks, BOT, [{"goal": "inspect", "agent_type": "gitter"}], [_stock_id(1)])
    _, (diff,) = _spawn(hooks, git, [{"goal": "diff it", "agent_type": "differ"}], [_stock_id(2)])
    _, (deep,) = _spawn(hooks, diff, [{"goal": "go on"}], [_stock_id(3)])

    for child in (diff, deep):
        verdicts = [hooks.tool("terminal", {"command": c}, child).action for c in ("git diff HEAD", "git status", "ls")]
        assert verdicts == [None, "block", "block"], child


def test_disjoint_bash_scopes_leave_a_child_no_terminal_command(make, isolated_home):
    _agent(isolated_home / "agents", "gitter", "G", tools=["Bash(git status:*)", "Task"])
    _agent(isolated_home / "agents", "lister", "L", tools=["Bash(ls:*)"])
    _, hooks = make("balanced")
    _, (git,) = _spawn(hooks, BOT, [{"goal": "inspect", "agent_type": "gitter"}], [_stock_id(1)])
    _, (lister,) = _spawn(hooks, git, [{"goal": "list", "agent_type": "lister"}], [_stock_id(2)])

    assert [hooks.tool("terminal", {"command": c}, lister).action for c in ("git status", "ls")] == ["block", "block"]


def _raw_agent(folder, name, front):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ("%s.md" % name)).write_text("---\nname: %s\ndescription: d\n%s\n---\nBODY\n" % (name, front),
                                           encoding="utf-8")


@pytest.mark.parametrize("name, front, want", [
    ("none", "tools: []", ["block", "block", "block"]),
    ("dashes", "tools:\n- Read\n- Grep", ["block", None, None]),
    ("comment", "tools: [Read]  # read only", ["block", None, "block"]),
    ("quoted", "tools: \"Read, Grep\"", ["block", None, None]),
])
def test_tool_lists_are_read_as_yaml_and_an_empty_one_grants_nothing(make, isolated_home, name, front, want):
    _raw_agent(isolated_home / "agents", name, front)
    _, hooks = make("balanced")
    _, (child,) = _spawn(hooks, BOT, [{"goal": "work", "agent_type": name}], [_stock_id(1)])
    calls = (("terminal", {"command": "ls"}), ("read_file", {"path": "a"}), ("search_files", {"pattern": "x"}))

    assert [hooks.tool(t, a, child).action for t, a in calls] == want
    if name == "none":
        assert hooks.tool("delegate_task", {"tasks": [{"goal": "more"}]}, child).action == "block"


@pytest.mark.parametrize("front", ["tools: 5", "tools: {Read: yes}", "tools: [Read, [Bash]]", "disallowedTools: 7",
                                   "tools: [Read"])
def test_a_definition_with_malformed_permissions_is_rejected(make, isolated_home, front, caplog):
    from subagents.registry import Registry, UnknownAgentType

    _raw_agent(isolated_home / "agents", "broken", front)
    registry = Registry(isolated_home.parent, hermes_home=isolated_home, home=isolated_home.parent,
                        skills_root=isolated_home / "no-skills")

    with pytest.raises(UnknownAgentType), caplog.at_level(logging.WARNING):
        registry.find("broken")
    assert "broken" in caplog.text
