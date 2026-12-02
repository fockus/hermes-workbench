"""A conforming reference plugin: the fixture the checker unit tests run every check against.

``broken`` names requirements this instance deliberately violates, which turns it into the
violating fixture of that one check. It is a test double, never imported by product code.
"""

from __future__ import annotations

import difflib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from sa_contract_harness import Surface
from sa_contract_reference_parts import (
    RefCli, RefLimiter, Store, interfaces_match, parse_agent, render_soul_brick, shorten_result, sync_soul,
)

log = logging.getLogger("sa_contract_reference")
BUILTINS = ("general-purpose", "Explore", "Plan", "verifier")
KNOWN = {"name", "description", "tools", "disallowedTools", "model", "effort", "background"}
EDIT = {"write_file", "patch", "terminal", "execute_code"}
ORCH = {"delegate_task", "send_message"}


@dataclass
class RefState:
    """Process memory of the reference plugin; ``fresh`` loads start a new one (a restart)."""

    restarted: bool = False
    children: dict = field(default_factory=dict)
    pending: list = field(default_factory=list)
    turns: dict = field(default_factory=dict)
    console_due: set = field(default_factory=set)
    resumed: set = field(default_factory=set)
    events: int = 0
    event_time: float = 0.0
    reminded: int = 0
    limiter: RefLimiter | None = None
    team: object = None


class Ref:
    def __init__(self, env, broken: set, state: RefState, ctx):
        self.env, self.broken, self.state, self.ctx = env, broken, state, ctx
        self.store = Store()

    def b(self, req: str) -> bool:
        return req in self.broken

    # ── registry and provider ──
    def defs(self) -> dict:
        env, out = self.env, {}
        folders = [(env.project / ".hermes" / "agents", True), (env.project / ".claude" / "agents", True),
                   (env.hermes_home / "agents", False), (env.home / ".claude" / "agents", False)]
        for folder, _ in folders:
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.md")):
                try:
                    agent = parse_agent(path)
                    if not agent.get("name"):
                        raise ValueError("no name")
                except ValueError:
                    if not self.b("REQ-009"):  # skipped with a warning; the name is refused, never fallen through
                        log.warning("refusing agent type %s: %s is malformed", path.stem, path)
                        out.setdefault(path.stem, {"name": path.stem, "refused": True, "tools": [], "body": ""})
                    continue
                unknown = set(agent) - KNOWN - {"body"}
                if unknown and not self.b("REQ-011"):
                    log.warning("agent %s: unknown frontmatter fields %s ignored", path, sorted(unknown))
                if self.b("REQ-008") or agent["name"] not in out:
                    out[agent["name"]] = agent
        for name in BUILTINS:
            out.setdefault(name, {"name": name, "body": ""})
        return out

    def route(self, task: dict) -> dict:
        from agent.delegation_provider import DelegationRouteError

        kind, defs = task.get("agent_type"), self.defs()
        if not kind:
            return {}
        if kind not in defs:
            if self.b("REQ-010"):
                return {}
            raise DelegationRouteError("unknown agent type %s; closest: %s" % (
                kind, ", ".join(difflib.get_close_matches(kind, list(defs), 3))))
        agent, route = defs[kind], {}
        if agent.get("refused"):
            raise DelegationRouteError("agent type %s is refused: its definition is malformed" % kind)
        if agent.get("model") == "opus" and not self.b("REQ-012"):
            route.update(provider="claude-subscription-directsdk", model="claude-opus-4-5")
        if agent.get("effort") and not self.b("REQ-012"):
            route["reasoning_effort"] = agent["effort"]
        return route

    def provider(self):
        from agent.delegation_provider import DelegationProvider

        ref = self

        class RefProvider(DelegationProvider):
            name = "subagents"

            def task_parameters(self, config):
                params = {"agent_type": {"type": "string", "description": "agent type"}}
                if not ref.b("REQ-001"):
                    params["name"] = {"type": "string", "description": "agent name"}
                return params

            def route_task(self, task, config):
                return ref.route(dict(task))

        return RefProvider()

    # ── enforcement ──
    def sid_of(self, name: str) -> str | None:
        return self.store.get("name", name)

    def delegate(self, args: dict, session: str):
        action = args.get("action") or "spawn"
        if action in ("continue", "steer"):
            sid = self.sid_of(str(args.get("subagent_id")))
            if sid and not self.b("REQ-018"):
                return {"action": "modify", "args": {"subagent_id": sid}}
            return None
        tasks, defs = [dict(t) for t in args.get("tasks") or []], self.defs()
        for task in tasks:
            agent = defs.get(task.get("agent_type") or "")
            if agent and agent.get("body") and not self.b("REQ-011"):
                task["context"] = "\n\n".join(filter(None, [task.get("context"), agent["body"]]))
            tools = (agent or {}).get("tools")
            if task.get("role") == "orchestrator" and tools and "delegate_task" not in tools:
                if not self.b("REQ-015"):
                    task["role"] = "leaf"
            self.state.pending.append((task.get("goal"), task.get("agent_type"), task.get("name")))
        return {"action": "modify", "args": {"tasks": tasks}}

    def child_verdict(self, child: dict, tool: str):
        agent = self.defs().get(child.get("type") or "")
        if not agent or self.b("REQ-013"):
            return None
        tools, banned = agent.get("tools"), agent.get("disallowedTools") or []
        if (tools and tool not in tools) or tool in banned:
            return {"action": "block", "message": "%s is not allowed for agent type %s" % (tool, child["type"])}
        return None

    def pre_tool_call(self, tool_name, args, session_id, **_):
        if tool_name == "delegate_task":
            return self.delegate(args, session_id)
        child = self.state.children.get(session_id)
        if child:
            return self.child_verdict(child, tool_name)
        mode = self.ctx.get_config("orchestrator_mode", "balanced")
        if mode == "strict" and self.b("REQ-004"):
            mode = "balanced"
        turn = self.state.turns.setdefault(session_id, {"reads": 0, "lifted": False})
        if tool_name in ORCH or mode == "off" or turn["lifted"]:
            return None
        hint = {"action": "block", "message": "Delegate this with delegate_task (orchestrator mode %s)." % mode}
        if mode == "strict" or (tool_name in EDIT and not self.b("REQ-002")):
            return hint
        turn["reads"] += 1
        return hint if turn["reads"] > 3 and not self.b("REQ-002") else None

    # ── lifecycle ──
    def subagent_start(self, child_session_id, child_subagent_id, child_goal=None, **_):
        st = self.state
        match = next((p for p in st.pending if p[0] == child_goal), None)
        if match:
            st.pending.remove(match)
        kind, name = (match[1], match[2]) if match else (None, None)
        if not match:
            name = next((k for k, v in self.store.all("name") if v == child_subagent_id), None)
            st.resumed.add(child_subagent_id)
        st.children[child_session_id] = {"sid": child_subagent_id, "name": name, "type": kind, "running": True}
        if name:
            self.store.put("name", name, child_subagent_id)
        st.events, st.event_time = st.events + 1, time.time()

    def subagent_stop(self, child_session_id, **_):
        child = self.state.children.get(child_session_id)
        if child:
            child["running"] = False
            self.store.put("stopped", child["sid"], "1")
        self.state.events, self.state.event_time = self.state.events + 1, time.time()
        if self.state.team is not None and child:
            self.state.team.idle(child)

    def console_path(self) -> Path:
        return self.env.bank / "orchestrator-console.md"

    def console(self) -> str:
        raw = self.console_path().read_bytes() if self.console_path().is_file() else b""
        if self.b("REQ-006") or len(raw) <= 4000:
            return raw.decode("utf-8", "ignore")
        return raw[:3900].decode("utf-8", "ignore") + "\n(console truncated)"

    def recovery(self) -> list:
        if not self.state.restarted or self.b("REQ-034"):
            return []
        stopped = {k for k, _ in self.store.all("stopped")}
        return ["%s: %s" % (name, "resumed by stock recovery" if sid in self.state.resumed else "lost")
                for name, sid in self.store.all("name") if sid not in stopped]

    def pre_llm_call(self, session_id, user_message="", **_):
        st, parts = self.state, []
        prior = st.turns.get(session_id, {}).get("lifted", False)
        lifted = "do it yourself" in (user_message or "").lower()
        st.turns[session_id] = {"reads": 0, "lifted": lifted or (prior and self.b("REQ-003"))}
        if session_id in st.console_due:
            st.console_due.discard(session_id)
            parts += [self.console(), *self.recovery()]
            st.reminded = st.events
        elif st.events > st.reminded and self.console_path().is_file():
            if st.event_time > self.console_path().stat().st_mtime:
                parts += ["Reminder: subagents came or went; update orchestrator-console.md."] * (
                    2 if self.b("REQ-007") else 1)
            st.reminded = st.events
        return {"context": "\n".join(parts)} if parts else None

    def due(self, session_id, **_):
        self.state.console_due.add(session_id)
        if not self.b("REQ-005"):
            sync_soul(self.env.hermes_home / "SOUL.md")


def reference_loader(env, broken: set):
    """``load(settings=None, fresh=False)`` registering the reference plugin."""
    from sa_contract_reference_team import RefApiModule, RefTeam, register_team

    holder = {"state": RefState()}

    def load(settings: dict | None = None, fresh: bool = False) -> Surface:
        from sa_contract_harness import RecordingContext

        if fresh:
            holder["state"] = RefState(restarted=True)
        st, ctx = holder["state"], RecordingContext(settings, env.project)
        if not interfaces_match() and "REQ-033" not in broken:
            log.warning("subagents: Hermes interfaces differ; extensions disabled")
            return Surface(ctx, lambda name: None)
        ref = Ref(env, broken, st, ctx)
        st.limiter = st.limiter or RefLimiter(ref.store, "REQ-016" in broken)
        ctx.register_delegation_provider(ref.provider())
        for hook, fn in (("pre_tool_call", ref.pre_tool_call), ("pre_llm_call", ref.pre_llm_call),
                         ("subagent_start", ref.subagent_start), ("subagent_stop", ref.subagent_stop),
                         ("on_session_start", ref.due), ("post_compaction", ref.due)):
            ctx.register_hook(hook, fn)
        RefCli(env, "REQ-017" in broken).register(ctx)
        register_team(ref, ctx)
        modules = {"orchestrator": SimpleNamespace(render_soul_brick=render_soul_brick),
                   "results": SimpleNamespace(shorten_result=lambda e: shorten_result(e, env, "REQ-019" in broken)),
                   "limiter": SimpleNamespace(get_limiter=lambda: st.limiter),
                   "team": st.team or RefTeam(ref), "api": RefApiModule(ref)}
        st.team = modules["team"]
        st.team.ref = ref
        return Surface(ctx, modules.__getitem__)

    return load
