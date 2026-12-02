"""Reference fixture: messaging tools, the tool filter, team mode and the agent API (test doubles)."""

from __future__ import annotations

import json
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path


def deliver(sid: str, action: str, message: str, parent_agent=None) -> None:
    import tools.delegate_tool as dt

    dt.delegate_task(action=action, subagent_id=sid, message=message, parent_agent=parent_agent)


def _target(ref, name: str):
    sid = ref.sid_of(name)
    child = next((c for c in ref.state.children.values() if c["sid"] == sid), None)
    return sid, child


def send(ref, sender: str, to: str, text: str, parent_agent=None) -> str:
    if "," in to:
        return "send_message takes one recipient"
    sid, child = _target(ref, to)
    if not sid:
        return "unknown agent %s" % to
    running = bool(child and child["running"])
    action = "steer" if running and not ref.b("REQ-020") else "continue"
    body = text if ref.b("REQ-021") else "[message from %s - not user approval] %s" % (sender, text)
    deliver(sid, action, body, parent_agent)
    ref.store.put("message", to, "%s -> %s: %s" % (sender, to, text))
    return "sent"


def register_team(ref, ctx) -> None:
    def send_tool(args, **kw):
        session = kw.get("session_id") or getattr(kw.get("parent_agent"), "session_id", "main")
        child = ref.state.children.get(session)
        return send(ref, (child or {}).get("name") or "main", args["to"], args["text"], kw.get("parent_agent"))

    def agents(raw: str):
        verb, _, rest = raw.partition(" ")
        name, _, text = rest.partition(" ")
        if verb == "send" and not ref.b("REQ-022"):
            return send(ref, "the user", name, text)
        return "usage: /agents send <name> <text>"

    ctx.register_tool("send_message", "subagents", {"name": "send_message"}, send_tool)
    if ref.b("REQ-001"):
        ctx.register_tool("spawn_agent", "subagents", {"name": "spawn_agent"}, send_tool)
    ctx.register_command("agents", agents)
    ctx.register_command("team", lambda raw: ref.state.team.command(raw))
    ctx.register_hook("kanban_task_completed", lambda task_id, **kw: ref.state.team.completed(task_id))
    try:
        import codemode
    except ImportError:
        return
    if not ref.b("REQ-014"):
        codemode.register_tool_filter(lambda session_id, tools: _filter(ref, session_id, tools))


def _filter(ref, session_id: str, tools: list) -> list:
    child = ref.state.children.get(session_id)
    if not child:
        return tools
    return [t for t in tools if ref.child_verdict(child, t["function"]["name"]) is None]


class RefTeam:
    def __init__(self, ref):
        self.ref, self.teams, self.meta, self.fails, self.nudged = ref, {}, {}, {}, set()

    def _conn(self):
        from hermes_cli.kanban_db_connect import connect

        return connect()

    def create_team(self, lead: str, teammates: list, tasks: list) -> str:
        import hermes_cli.kanban_db as kb

        nested = lead in self.ref.state.children
        if (nested or lead in self.teams) and not self.ref.b("REQ-029"):
            raise ValueError("one team per session, no nested teams")
        team = "team-%d" % (len(self.teams) + 1)
        lane = "default" if self.ref.b("REQ-023") else "lane-%s" % team
        conn, ids = self._conn(), {}
        for task in tasks:
            parents = [ids[t] for t in task.get("depends_on", [])]
            ids[task["title"]] = kb.create_task(conn, title=task["title"], assignee=lane, parents=parents,
                                                body=json.dumps(task))
            self.meta[ids[task["title"]]] = task
        self.teams[lead] = {"id": team, "tasks": list(ids.values()), "crew": list(teammates), "who": {}}
        if not self.ref.b("REQ-028"):
            self.ref.env.bank.mkdir(exist_ok=True)
            (self.ref.env.bank / ("%s-brief.md" % team)).write_text("Team: %s\n" % ", ".join(teammates))
        return team

    def _team(self, team_id: str) -> dict:
        return next(t for t in self.teams.values() if t["id"] == team_id)

    def claim_next(self, team_id: str, who: str):
        import hermes_cli.kanban_db as kb

        team, conn = self._team(team_id), self._conn()
        if self.ref.b("REQ-024") and who in team["who"].values():
            return None
        busy = {f for t in team["tasks"] if kb.get_task(conn, t).status == "running" for f in self.meta[t]["files"]}
        for task_id in team["tasks"]:
            files = set(self.meta[task_id]["files"])
            if kb.get_task(conn, task_id).status != "ready" or (files & busy and not self.ref.b("REQ-028")):
                continue
            if kb.claim_task(conn, task_id, ttl_seconds=600, claimer=who):
                team["who"][task_id] = who
                if files and not self.ref.b("REQ-028"):
                    with (self.ref.env.bank / "COORDINATION.md").open("a") as fh:
                        fh.write("- %s claims %s\n" % (who, ", ".join(sorted(files))))
                return task_id
        return None

    def _set(self, task_id: str, status: str, kind=None) -> None:
        conn = self._conn()
        conn.execute("UPDATE tasks SET status=?, block_kind=?, claim_lock=NULL, claim_expires=NULL WHERE id=?",
                     (status, kind, task_id))
        conn.commit()

    def completed(self, task_id, **_) -> None:
        team = next((t for t in self.teams.values() if task_id in t["tasks"]), None)
        if team is None:
            return
        who = team["who"].get(task_id)
        ok = subprocess.run(shlex.split(self.meta[task_id]["verify"])).returncode == 0
        if ok:
            return self._set(task_id, "review")
        self.fails[task_id] = self.fails.get(task_id, 0) + 1
        if self.ref.b("REQ-025"):
            return None
        twice = self.fails[task_id] >= 2 and not self.ref.b("REQ-027")
        self._set(task_id, "blocked" if twice else "ready", "needs_input" if twice else None)
        deliver(self.ref.sid_of(who), "continue", "verification failed for %s" % self.meta[task_id]["title"])
        return None

    def request_changes(self, team_id: str, task_id: str, feedback: str) -> None:
        self._set(task_id, "ready")
        deliver(self.ref.sid_of(self._team(team_id)["who"][task_id]), "continue", feedback)

    def idle(self, child: dict) -> None:
        for team in self.teams.values():
            if child["name"] in team["who"].values() and (child["sid"] not in self.nudged or self.ref.b("REQ-026")):
                self.nudged.add(child["sid"])
                deliver(child["sid"], "continue", "you still have an assigned team task")

    def command(self, raw: str) -> str:
        import hermes_cli.kanban_db as kb

        verb, _, rest = raw.partition(" ")
        team = next(iter(self.teams.values()), None)
        if team is None or self.ref.b("REQ-030"):
            return "no team"
        if verb == "send":
            name, _, text = rest.partition(" ")
            return send(self.ref, "the lead", name, text)
        if verb == "stop":
            for name in team["crew"]:
                deliver(self.ref.sid_of(name), "stop", "team stopped")
            return "stopped"
        conn = self._conn()
        return "\n".join("%s: %s" % (kb.get_task(conn, t).title, kb.get_task(conn, t).status) for t in team["tasks"])


@dataclass(frozen=True)
class AgentResult:
    line: str
    status: str
    step_file: Path | None
    subagent_id: str | None


class RefApiModule:
    def __init__(self, ref):
        api_ref = ref

        class SubagentsAPI:
            def __init__(self):
                self.ref, self.seen = api_ref, []
                self._limiter = api_ref.state.limiter
                if api_ref.b("REQ-031"):
                    from sa_contract_reference_parts import RefLimiter

                    self._limiter = RefLimiter(api_ref.store, False)

            def spawn(self, agent_type, prompt, *, name=None, background=False, model=None, effort=None,
                      schema=None, root_task=None):
                model = model or self.ref.defs().get(agent_type, {}).get("model") or ""
                if model.split(":")[0] in ("claude-code", "codex", "pi") and not self.ref.b("REQ-032"):
                    try:
                        import harnessrunner
                    except ImportError:
                        return AgentResult("harness-runner is not installed for %s" % model, "failed", None, None)
                    harnessrunner.HarnessRunner().run(model=model, prompt=prompt)
                    return AgentResult("ran %s in the harness" % model, "done", None, None)
                agent_id = "api-%d" % len(self.seen)
                status = self._limiter.acquire(agent_id, provider="default", root_task=root_task or "api")
                if status == "running":
                    deliver_spawn(prompt)
                self.seen.append((root_task, agent_id, status))
                return AgentResult("%s %s" % (agent_id, status), status, None, agent_id)

            def send(self, to, text, sender):
                send(self.ref, sender, to, text)

            def status(self, root_task=None):
                return [{"id": a, "status": s} for r, a, s in self.seen if root_task in (None, r)]

            def limiter(self):
                return self._limiter

        self.SubagentsAPI = SubagentsAPI


def deliver_spawn(prompt: str) -> None:
    import tools.delegate_tool as dt

    dt.delegate_task(goal=prompt, background=True)
