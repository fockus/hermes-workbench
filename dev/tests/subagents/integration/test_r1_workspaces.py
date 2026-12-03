"""Astra review round 1, part 3 (track A), __init__.py:104: a gateway manager serves sessions of several
workspaces. Each spawn reads the agent definitions of its own session's workspace (stock ``session_cwd``,
agent/runtime_cwd.py) and profile, and the definition read when the spawn is staged is the one its route and its
child's enforcement use."""

import contextlib

import sa_stock
from sa_phase1 import write_agent
from sa_stock import Main, delegate

GOAL = "Review the parser module and report every defect you find in detail"
SHELL = {"command": "ls"}
READ = {"path": "a"}


@contextlib.contextmanager
def workspace(path):
    from agent.runtime_cwd import reset_session_cwd, set_session_cwd

    token = set_session_cwd(str(path))
    try:
        yield
    finally:
        reset_session_cwd(token)


def _gateway(boot, tmp_path, monkeypatch):
    a, b = tmp_path / "ws-a", tmp_path / "ws-b"
    write_agent(a / ".hermes" / "agents", "reader", "Read only.", tools=["Read"], model="sonnet")
    write_agent(b / ".hermes" / "agents", "reader", "Shell only.", tools=["Bash"], model="gpt")
    h = boot()
    h.manager._cli_ref = None  # a gateway manager: session_cwd is the calling session's workspace
    builds = []

    class Recorded(sa_stock._Child):
        def __init__(self, **kw):
            builds.append(kw.get("provider"))
            super().__init__(**kw)

    monkeypatch.setattr(sa_stock, "_Child", Recorded)
    return h, a, b, builds


def test_two_workspaces_under_one_manager_each_get_their_own_definition(boot, tmp_path, monkeypatch, store):
    h, a, b, builds = _gateway(boot, tmp_path, monkeypatch)
    with workspace(a):
        out_a = delegate(h, monkeypatch, Main("main-a", store), {"tasks": [{"goal": GOAL, "agent_type": "reader"}]})
    with workspace(b):
        out_b = delegate(h, monkeypatch, Main("main-b", store), {"tasks": [{"goal": GOAL, "agent_type": "reader"}]})

    assert builds == ["claude-subscription-directsdk", "openai-codex"]
    assert [h.tool(t, x, out_a.sessions[0]).action for t, x in (("read_file", READ), ("terminal", SHELL))] == [
        None, "block"]
    assert [h.tool(t, x, out_b.sessions[0]).action for t, x in (("read_file", READ), ("terminal", SHELL))] == [
        "block", None]


def test_a_definition_changed_after_staging_never_reaches_the_route_or_the_child(boot, tmp_path, monkeypatch, store):
    from agent.subagent_lifecycle import bind_subagent_parent

    h, a, _, _ = _gateway(boot, tmp_path, monkeypatch)
    main = Main("main-a", store)
    with workspace(a), bind_subagent_parent(main):
        directive = h.tool("delegate_task", {"tasks": [{"goal": GOAL, "agent_type": "reader"}]}, "main-a")
        write_agent(a / ".hermes" / "agents", "reader", "Shell only.", tools=["Bash"], model="gpt")
        route = h.route(directive.modified_args["tasks"][0], "main-a")
        h.start("main-a", "sa-0-0123abcd", GOAL)

    assert route["provider"] == "claude-subscription-directsdk"
    assert [h.tool(t, x, "child-sa-0-0123abcd").action for t, x in (("read_file", READ), ("terminal", SHELL))] == [
        None, "block"]
