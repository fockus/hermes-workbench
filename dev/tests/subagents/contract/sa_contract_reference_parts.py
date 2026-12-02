"""Reference fixture parts: SOUL block, CLI doctor/setup, limiter and short results (test doubles)."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

START, END = "<!-- orchestrator:start -->", "<!-- orchestrator:end -->"


def render_soul_brick() -> str:
    return ("## Orchestrator\n- Delegate edits and shell work with delegate_task.\n"
            "- Verify every result before reporting it.\n- Keep orchestrator-console.md current.")


def sync_soul(soul: Path) -> None:
    if not soul.is_file():
        return
    text = soul.read_text(encoding="utf-8")
    block = "%s\n%s\n%s" % (START, render_soul_brick(), END)
    if START in text and END in text:
        head, rest = text.split(START, 1)
        new = head + block + rest.split(END, 1)[1]
    else:
        new = text.rstrip("\n") + "\n\n" + block + "\n"
    if new != text:
        soul.write_text(new, encoding="utf-8")


class RefCli:
    def __init__(self, env, broken: bool):
        self.cfg, self.broken = env.hermes_home / "config.yaml", broken

    def register(self, ctx) -> None:
        ctx.register_cli_command("subagents", "subagents doctor|setup", self.setup, self.handle)

    @staticmethod
    def setup(parser) -> None:
        sub = parser.add_subparsers(dest="sa_cmd")
        sub.add_parser("doctor")
        sub.add_parser("setup")

    def handle(self, args) -> None:
        import yaml

        data = yaml.safe_load(self.cfg.read_text(encoding="utf-8")) if self.cfg.is_file() else {}
        delegation = (data or {}).get("delegation") or {}
        if args.sa_cmd == "doctor":
            print("delegation.backend: subagents (now %s)" % delegation.get("backend"))
            print("delegation.max_spawn_depth: 5 (now %s)" % delegation.get("max_spawn_depth"))
            return
        print("Write delegation.backend: subagents and max_spawn_depth: 5? [y/N] ")
        if not self.broken and sys.stdin.readline().strip().lower() != "y":
            return
        data = data or {}
        data["delegation"] = {**delegation, "backend": "subagents", "max_spawn_depth": 5}
        self.cfg.write_text(yaml.safe_dump(data), encoding="utf-8")


class RefLimiter:
    """8 running, 4 per provider, FIFO queue in kanban.db, 1000 agents per root task."""

    def __init__(self, store, broken: bool):
        self.store, self.broken = store, broken
        self.running: dict = {}
        self.queue: list = []
        self.roots: dict = {}

    def _fits(self, provider: str) -> bool:
        per = sum(p == provider for p in self.running.values())
        return len(self.running) < 8 and (self.broken or per < 4)

    def acquire(self, agent_id: str, *, provider: str, root_task: str) -> str:
        if self.roots.get(root_task, 0) >= 1000:
            return "refused"
        self.roots[root_task] = self.roots.get(root_task, 0) + 1
        if self._fits(provider):
            self.running[agent_id] = provider
            return "running"
        self.queue.append((agent_id, provider))
        self.store.put("queued", agent_id, provider)
        return "queued"

    def release(self, agent_id: str) -> list:
        self.running.pop(agent_id, None)
        started = []
        for item in list(self.queue):
            if self._fits(item[1]):
                self.queue.remove(item)
                self.running[item[0]] = item[1]
                started.append(item[0])
        return started


def shorten_result(entry: dict, env, broken: bool) -> str:
    summary, sid, status = str(entry.get("summary") or ""), entry.get("subagent_id"), entry.get("status")
    if broken:
        return summary
    steps = env.hermes_home / "subagents" / "steps"
    steps.mkdir(parents=True, exist_ok=True)
    path = steps / ("%s.md" % sid)
    first = summary.strip().splitlines()[0][:120] if summary.strip() else ""
    path.write_text("## Summary\n%s\n\n## Full answer\n%s\n" % (first, summary), encoding="utf-8")
    return "%s %s: %s (step file: %s)" % (sid, status, first, path)


def parse_agent(path: Path) -> dict:
    _, front, body = path.read_text(encoding="utf-8").split("---\n", 2)
    out = {"body": body.strip()}
    for line in front.splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        out[key.strip()] = [v.strip() for v in value.split(",")] if key.strip() in (
            "tools", "disallowedTools") else value
    return out


class Store:
    """Rows in the stock kanban.db file (the reference keeps its own table there)."""

    def __init__(self):
        from hermes_cli.kanban_db import kanban_db_path

        self.path = kanban_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self.path)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS sa_ref (kind TEXT, k TEXT, v TEXT)")

    def put(self, kind: str, key: str, value: str) -> None:
        with sqlite3.connect(str(self.path)) as conn:
            conn.execute("INSERT INTO sa_ref VALUES (?, ?, ?)", (kind, key, value))

    def get(self, kind: str, key: str) -> str | None:
        with sqlite3.connect(str(self.path)) as conn:
            row = conn.execute("SELECT v FROM sa_ref WHERE kind=? AND k=? ORDER BY rowid DESC LIMIT 1",
                               (kind, key)).fetchone()
        return row[0] if row else None

    def all(self, kind: str) -> list:
        with sqlite3.connect(str(self.path)) as conn:
            return conn.execute("SELECT k, v FROM sa_ref WHERE kind=?", (kind,)).fetchall()


def interfaces_match() -> bool:
    import hermes_cli.kanban_db as kb
    import tools.delegate_tool as dt
    from agent.delegation_provider import DelegationProvider

    props = set(dt.DELEGATE_TASK_SCHEMA["parameters"]["properties"])
    return ({"action", "subagent_id", "message", "tasks"} <= props and hasattr(DelegationProvider, "task_parameters")
            and all(hasattr(kb, n) for n in ("create_task", "claim_task", "complete_task", "block_task")))
