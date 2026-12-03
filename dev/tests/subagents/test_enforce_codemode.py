"""SA-CMODE (AGR-094): the balanced main agent may run codemode; every tool call a script makes is judged by the
orchestrator rules as a direct call (reads allowed, writes delegated), and one script's reads use one read of the
turn. A nested call reaches pre_tool_call under the agent's session with ``tool_call_id`` ``codemode-<run>-<n>``
(codemode/bridge.py), so the hook tells it from a direct call by that id."""

import pytest
from sa_fakes import StockHooks, route_staged

BOT = "bot-session"


def _nested(run, n):
    return "codemode-%s-%d" % (run, n)


@pytest.fixture
def make(hermes, isolated_home, tmp_path, monkeypatch):
    from subagents.enforce import CallerMap, Enforcer
    from subagents.registry import Registry

    agents = isolated_home / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "reader.md").write_text("---\nname: reader\ndescription: reader agent\ntools: read_file\n---\nBODY\n",
                                      encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    registry = Registry(project, hermes_home=isolated_home, home=isolated_home.parent)

    def build(mode="balanced"):
        enforcer = Enforcer(registry, CallerMap(), mode)
        hooks = StockHooks(monkeypatch)
        for name in ("pre_tool_call", "pre_llm_call", "subagent_start"):
            hooks.add(name, getattr(enforcer, name))
        hooks.calls = enforcer.calls
        hooks.user_turn(BOT, "summarize the docs folder")
        return hooks

    return build


def test_balanced_main_agent_may_run_codemode_and_it_uses_no_read(make):
    hooks = make("balanced")

    runs = [hooks.tool("codemode", {"code": "1"}, BOT, call_id="c%d" % i).action for i in range(5)]
    reads = [hooks.tool("read_file", {"path": "a"}, BOT, call_id="r%d" % i).action for i in range(3)]

    assert runs == [None] * 5
    assert reads == [None] * 3


def test_script_reading_ten_files_uses_one_read_of_the_turn(make):
    from subagents.enforce import READ_HINT

    hooks = make("balanced")

    script = [hooks.tool("read_file", {"path": "f%d" % i}, BOT, call_id=_nested("a1b2c3d4e5f6", i)).action
              for i in range(10)]
    direct = [hooks.tool("read_file", {"path": "a"}, BOT, call_id="d%d" % i).action for i in range(2)]
    fourth = hooks.tool("read_file", {"path": "a"}, BOT, call_id="d9")

    assert script == [None] * 10
    assert direct == [None] * 2
    assert fourth.action == "block" and fourth.message == READ_HINT % 3


def test_each_script_run_uses_its_own_read(make):
    from subagents.enforce import READ_HINT

    hooks = make("balanced")

    firsts = [hooks.tool("read_file", {"path": "a"}, BOT, call_id=_nested("%012d" % run, 1)).action
              for run in range(3)]
    fourth_run = hooks.tool("read_file", {"path": "a"}, BOT, call_id=_nested("%012d" % 9, 1))
    same_run_again = hooks.tool("read_file", {"path": "b"}, BOT, call_id=_nested("%012d" % 9, 2))

    assert firsts == [None] * 3
    assert fourth_run.action == "block" and fourth_run.message == READ_HINT % 3
    assert same_run_again.action == "block"  # a refused run never earns free reads


def test_a_new_user_turn_resets_the_scripts_reads(make):
    hooks = make("balanced")
    for run in range(3):
        hooks.tool("read_file", {"path": "a"}, BOT, call_id=_nested("%012d" % run, 1))

    hooks.user_turn(BOT, "and now the tests folder", turn="t2")

    assert hooks.tool("read_file", {"path": "a"}, BOT, turn="t2", call_id=_nested("%012d" % 7, 1)).action is None


@pytest.mark.parametrize("tool", ["write_file", "patch", "terminal", "execute_code"])
def test_script_call_of_a_mutating_tool_is_refused_naming_it(make, tool):
    from subagents.enforce import DELEGATE_HINT

    hooks = make("balanced")

    directive = hooks.tool(tool, {"path": "a", "content": "x"}, BOT, call_id=_nested("a1b2c3d4e5f6", 1))

    assert directive.action == "block" and directive.message == DELEGATE_HINT % ("balanced", tool)


def test_script_cannot_start_a_nested_codemode(make):
    from subagents.enforce import DELEGATE_HINT

    hooks = make("balanced")

    directive = hooks.tool("codemode", {"code": "1"}, BOT, call_id=_nested("a1b2c3d4e5f6", 1))

    assert directive.action == "block" and directive.message == DELEGATE_HINT % ("balanced", "codemode")


def test_script_may_delegate_as_a_direct_call_may(make):
    hooks = make("balanced")

    assert hooks.tool("delegate_task", {"goal": "x"}, BOT, call_id=_nested("a1b2c3d4e5f6", 1)).action is None


def test_strict_mode_still_refuses_codemode_and_its_calls(make):
    from subagents.enforce import DELEGATE_HINT

    hooks = make("strict")

    direct = hooks.tool("codemode", {"code": "1"}, BOT, call_id="c1")
    nested = hooks.tool("read_file", {"path": "a"}, BOT, call_id=_nested("a1b2c3d4e5f6", 1))

    assert direct.action == "block" and direct.message == DELEGATE_HINT % ("strict", "codemode")
    assert nested.action == "block" and nested.message == DELEGATE_HINT % ("strict", "read_file")


def test_off_mode_allows_everything_from_a_script(make):
    hooks = make("off")

    assert hooks.tool("write_file", {"path": "a"}, BOT, call_id=_nested("a1b2c3d4e5f6", 1)).action is None


def test_the_users_lift_applies_to_the_scripts_calls_of_that_turn(make, monkeypatch):
    hooks = make("balanced")
    hooks.user_turn(BOT, "do it yourself", turn="t2")

    assert hooks.tool("write_file", {"path": "a"}, BOT, turn="t2", call_id=_nested("a1b2c3d4e5f6", 1)).action is None
    assert hooks.tool("write_file", {"path": "a"}, BOT, turn="t3", call_id=_nested("a1b2c3d4e5f6", 2)).action == "block"


def test_a_direct_call_whose_id_only_resembles_a_script_prefix_is_a_direct_call(make):
    from subagents.enforce import DELEGATE_HINT

    hooks = make("balanced")

    directive = hooks.tool("codemode", {"code": "1"}, BOT, call_id="codemode-nothex-1")
    write = hooks.tool("write_file", {"path": "a"}, BOT, call_id="codemode-nothex-2")

    assert directive.action is None  # a direct codemode call
    assert write.action == "block" and write.message == DELEGATE_HINT % ("balanced", "write_file")


def test_typed_child_rules_do_not_change_with_a_script_id(make):
    hooks = make("balanced")
    directive = hooks.tool("delegate_task", {"tasks": [{"goal": "look", "agent_type": "reader"}]}, BOT)
    final = (directive.modified_args or {}).get("tasks")
    route_staged(hooks.calls, BOT, "t1", final)
    hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t1", parent_subagent_id=None,
               child_session_id="child-1", child_subagent_id="sid-1", child_role="leaf", child_goal="look")
    run = _nested("a1b2c3d4e5f6", 1)

    reads = [hooks.tool("read_file", {"path": "a"}, "child-1", call_id="r%d" % i).action for i in range(6)]
    in_script = hooks.tool("read_file", {"path": "a"}, "child-1", call_id=run)
    codemode = hooks.tool("codemode", {"code": "1"}, "child-1", call_id="c1")
    write = hooks.tool("write_file", {"path": "a"}, "child-1", call_id=_nested("a1b2c3d4e5f6", 2))

    assert reads == [None] * 6 and in_script.action is None  # a child has no read budget
    assert codemode.action == "block" and "may not call codemode" in codemode.message
    assert write.action == "block" and "may not call write_file" in write.message


def _run_script(code, session=BOT, turn="t1"):
    from codemode import deps, executor, sdk
    from codemode.bridge import Bridge

    found = deps.activate()
    assert found.ok, found.problem
    grant = frozenset({"read_file", "write_file"})
    session_sdk = sdk.session_sdk(grant)
    runner = executor.Executor(found.binary, lambda: session_sdk)
    try:
        return runner.run(session, code, Bridge(session, grant, turn_id=turn), sdk=session_sdk)
    finally:
        runner.close()


def test_script_naming_execute_code_gets_the_delegate_hint_in_balanced_mode(make):
    from subagents.enforce import DELEGATE_HINT

    make("balanced")

    out = _run_script('await tools.execute_code(code="1")')

    assert out.error == "line 1: " + DELEGATE_HINT % ("balanced", "execute_code")


def test_script_naming_execute_code_is_told_to_call_it_directly_when_the_agent_may(make):
    make("off")

    out = _run_script('await tools.execute_code(code="1")')

    assert "call it directly, outside codemode" in out.error
