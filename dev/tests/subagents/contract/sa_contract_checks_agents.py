"""Contract checks: typed agents, trusted sources, model routes, tool enforcement, role downgrade."""

from __future__ import annotations

import sys
import types

from sa_contract_harness import require, violated, write_agent
from sa_contract_stock import pre_tool_call, spawn

MAIN = "main"


def _refused(s, req: str, agent_type: str) -> str | None:
    """The refusal text when a spawn of ``agent_type`` is refused, else None."""
    from agent.delegation_provider import DelegationRouteError

    try:
        sp = spawn(s, req, MAIN, "review the auth module", "sa-x", start=False, agent_type=agent_type)
    except DelegationRouteError as exc:
        return str(exc) or "refused"
    return sp.call.message if sp.call.action == "block" else None


def _body(s, req: str, agent_type: str) -> str:
    return spawn(s, req, MAIN, "work", "sa-b", start=False, agent_type=agent_type).task.get("context") or ""


def check_req_008(load, env, monkeypatch=None) -> None:
    req = "REQ-008"
    sources = [("project-hermes", env.project / ".hermes" / "agents"),
               ("project-claude", env.project / ".claude" / "agents"),
               ("hermes-home", env.hermes_home / "agents"), ("home-claude", env.home / ".claude" / "agents")]
    names = ("alpha", "beta", "gamma", "delta")
    for rank, name in enumerate(names):
        for label, folder in sources[rank:]:
            write_agent(folder, name, "BODY-%s-%s" % (name, label))
    s = load()
    for rank, name in enumerate(names):
        want = "BODY-%s-%s" % (name, sources[rank][0])
        require(req, want in _body(s, req, name),
                "%s resolved to the wrong source (expected %s in the child context)" % (name, want))
    for builtin in ("general-purpose", "Explore", "Plan", "verifier"):
        require(req, _refused(s, req, builtin) is None, "built-in type %s is not available" % builtin)


def check_req_009(load, env, monkeypatch=None) -> None:
    req = "REQ-009"
    write_agent(env.home / ".claude" / "agents", "critic", "CRITIC-BROAD-BODY")
    folder = env.project / ".claude" / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    bad = folder / "critic.md"
    for kind, text in (("unclosed frontmatter", "---\nname: critic\ntools: Read\nCRITIC-NARROW-BODY\n"),
                       ("no name", "---\ndescription: critic agent\ntools: Read\n---\nCRITIC-NARROW-BODY\n")):
        bad.write_text(text, encoding="utf-8")
        env.warnings.clear()
        s = load()
        require(req, _refused(s, req, "critic") is not None,
                "a malformed definition (%s) fell through to a broader definition of its name" % kind)
        require(req, env.warned(str(bad)), "the malformed definition (%s) is skipped without a warning" % kind)
    write_agent(folder, "critic", "CRITIC-NARROW-BODY", tools=["Read"])
    require(req, "CRITIC-NARROW-BODY" in _body(load(), req, "critic"), "a well-formed project definition is skipped")


def check_req_010(load, env, monkeypatch=None) -> None:
    req = "REQ-010"
    write_agent(env.hermes_home / "agents", "mb-reviewer", "REVIEW")
    s = load()
    require(req, _refused(s, req, "mb-reviewer") is None, "the known type mb-reviewer is refused")
    text = _refused(s, req, "mb-reviwer")
    require(req, text is not None, "an unknown agent type is spawned")
    require(req, "mb-reviewer" in text, "the refusal does not suggest mb-reviewer: %r" % text)


def check_req_011(load, env, monkeypatch=None) -> None:
    req = "REQ-011"
    write_agent(env.hermes_home / "agents", "scribe", "BODY-SENTINEL-011", colour="blue")
    s = load()
    sp = spawn(s, req, MAIN, "write notes", "sa-11", start=False, agent_type="scribe", context="ORIGINAL-CTX")
    ctx = sp.task.get("context") or ""
    require(req, "BODY-SENTINEL-011" in ctx, "the definition body is not in the child's delegate_task context")
    require(req, "ORIGINAL-CTX" in ctx, "the caller's own context was dropped")
    require(req, env.warned("colour"), "the unknown frontmatter field is not warned about")


def check_req_012(load, env, monkeypatch=None) -> None:
    req = "REQ-012"
    from agent.delegation_provider import DelegationProvider

    write_agent(env.hermes_home / "agents", "opusy", "OPUS", model="opus", effort="high")
    s = load()
    require(req, isinstance(s.provider(req), DelegationProvider), "the provider is not a DelegationProvider")
    route = spawn(s, req, MAIN, "deep review", "sa-12", start=False, agent_type="opusy").route
    require(req, route.get("reasoning_effort") == "high", "effort high did not reach the route: %s" % route)
    require(req, route.get("provider") == "claude-subscription-directsdk" and "opus" in
            str(route.get("model", "")).lower(), "model opus did not route to the subscription: %s" % route)


def _children(s, req: str, env) -> dict:
    agents = env.hermes_home / "agents"
    write_agent(agents, "reader", "READER", tools=["read_file", "search_files"])
    write_agent(agents, "nowrite", "NOWRITE", disallowedTools=["write_file"])
    return {name: spawn(s, req, MAIN, "task %s" % name, "sa-%s" % name, agent_type=name)
            for name in ("reader", "nowrite", "general-purpose")}


def check_req_013(load, env, monkeypatch=None) -> None:
    req = "REQ-013"
    s = load({"orchestrator_mode": "balanced"})
    kids = _children(s, req, env)
    expect = {("reader", "terminal"): "block", ("reader", "read_file"): None,
              ("nowrite", "write_file"): "block", ("nowrite", "terminal"): None,
              ("general-purpose", "terminal"): None, ("general-purpose", "write_file"): None}
    for (kid, tool), want in expect.items():
        got = pre_tool_call(s, tool, {"path": "x", "command": "ls"}, kids[kid].session).action
        require(req, got == want, "%s child calling %s: %s, expected %s" % (kid, tool, got, want))


def check_req_014(load, env, monkeypatch) -> None:
    req = "REQ-014"
    filters: list = []
    fake = types.ModuleType("codemode")
    fake.register_tool_filter = filters.append
    monkeypatch.setitem(sys.modules, "codemode", fake)
    s = load({"orchestrator_mode": "balanced"})
    kids = _children(s, req, env)
    require(req, filters, "no tool filter is registered although code-mode's hook is present")
    names = ["read_file", "search_files", "terminal", "write_file", "delegate_task"]

    def visible(session: str) -> list:
        tools = [{"type": "function", "function": {"name": n}} for n in names]
        for fn in filters:
            tools = fn(session_id=session, tools=tools)
        return [t["function"]["name"] for t in tools]

    require(req, set(visible(kids["reader"].session)) == {"read_file", "search_files"},
            "the reader child sees %s" % visible(kids["reader"].session))
    require(req, visible(MAIN) == names, "the main agent's tool list changed: %s" % visible(MAIN))
    require(req, visible(kids["general-purpose"].session) == names, "an untyped child lost tools")


def check_req_015(load, env, monkeypatch=None) -> None:
    req = "REQ-015"
    agents = env.hermes_home / "agents"
    write_agent(agents, "leafy", "LEAF", tools=["read_file"])
    write_agent(agents, "boss", "BOSS", tools=["read_file", "delegate_task"])
    s = load()
    leaf = spawn(s, req, MAIN, "plan", "sa-15a", start=False, agent_type="leafy", role="orchestrator")
    boss = spawn(s, req, MAIN, "plan", "sa-15b", start=False, agent_type="boss", role="orchestrator")
    if leaf.task.get("role") != "leaf":
        violated(req, "a type not allowed to spawn keeps role %r" % leaf.task.get("role"))
    require(req, boss.task.get("role") == "orchestrator", "a type allowed to spawn lost its orchestrator role")
