"""Reference plugin (test double): the engine API, the run store, limits, the summary and the diagram.
``broken`` names the requirement this instance violates. Never imported by product code."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from wf_reference_bridge import ACTIVE, Drive
from wf_reference_host import HermesHost, find_saved
from wf_reference_store import Kanban, Store

GUIDE, LARGE_AGENTS, LARGE_TOKENS, PER_AGENT_TOKENS = 10, 25, 1_500_000, 100_000
SECRET = re.compile(r"sk-[A-Za-z0-9_-]{12,}")
SHARED = threading.Lock()


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    status: str
    text: str
    result_path: Path | None
    journal_path: Path | None


def tokens(n: int) -> str:
    return "%dk" % (n // 1000) if n < 1_000_000 else "%.1fM" % (n / 1_000_000)


class WorkflowEngine:
    def __init__(self, host: Any = None, *, root: Path, broken: frozenset = frozenset()):
        self.root, self.broken = root, frozenset(broken)
        self.host = host or HermesHost(root, self.broken)

    def b(self, req: str) -> bool:
        return req in self.broken

    def available(self) -> bool:
        return shutil.which("node") is not None

    def concurrency(self) -> int:
        cpus = os.cpu_count() or 1
        return cpus if self.b("REQ-017") else max(1, min(16, cpus - 2))

    def source(self, script_or_name: str) -> str | None:
        if "export const meta" in script_or_name or "\n" in script_or_name:
            return script_or_name
        path = find_saved(script_or_name, self.root, self.broken)
        return path.read_text(encoding="utf-8") if path else None

    def _request(self, source: str, args: Any, budget: int | None, **extra: Any) -> dict:
        return {"script": source, "args": args, "budget": None if self.b("REQ-021") else budget,
                "concurrency": self.concurrency(), "journal": [], "agentLimit": None,
                "broken": sorted(self.broken), "dryRun": False, **extra}

    def estimate(self, script_or_name: str, args: Any = None) -> tuple[int, dict]:
        source = self.source(script_or_name) or ""
        done = Drive(self.root, self.host, self._request(source, args, None, dryRun=True), self.broken).run()
        return int(done.get("agentCount") or 0), done

    def run(self, script_or_name: str, args: Any = None, budget_tokens: int | None = None,
            entry: str = "user", approved: bool = False, on_event: Callable | None = None) -> RunSummary:
        with SHARED if self.b("REQ-032") else contextlib.nullcontext():
            return self._run(script_or_name, args, budget_tokens, entry, approved, on_event)

    def _run(self, script_or_name, args, budget, entry, approved, on_event) -> RunSummary:
        source = self.source(script_or_name)
        if source is None:
            return RunSummary("", "failed", "no saved workflow named %s" % script_or_name, None, None)
        store = Store(self.broken)
        store.prune()
        count, dry = self.estimate(source, args)
        warn = ""
        if (count > LARGE_AGENTS or (budget or 0) > LARGE_TOKENS) and not self.b("REQ-022"):
            warn = "large workflow: %d agents, budget %s tokens" % (count, tokens(budget or 0))
        limit = None
        if entry in ("cron", "socket") and not approved and not self.b("REQ-018"):
            # unanswered: always capped, a dry-run estimate cannot see agents a planner adds at run time
            limit = None if self.b("REQ-019") else GUIDE
        elif dry.get("status") != "refused" and count > GUIDE and not approved and not self.b("REQ-018"):
            if entry in ("user", "ultracode"):
                text = "approval needed: %d agents, ~%s tokens. Ask the user once, then call again with " \
                       "approved: true. %s" % (count, tokens(count * PER_AGENT_TOKENS), warn)
                return RunSummary("", "approval_needed", text.strip(), None, None)
        run_id = "wf-%d-%s" % (int(time.time()), secrets.token_hex(3))
        folder = store.create(run_id, source, {"args": args, "budget": budget, "entry": entry})
        if dry.get("status") in ("refused", "stopped"):
            return self._finish(run_id, folder, store, dry, {}, [], warn)
        return self._execute(run_id, folder, store, self._request(source, args, budget, agentLimit=limit),
                             on_event, warn)

    def resume(self, run_id: str, script: str | None = None) -> RunSummary:
        store = Store(self.broken)
        folder = store.runs / run_id
        if script:
            store.write(folder / "script.js", script)
        source = (folder / "script.js").read_text(encoding="utf-8")
        meta = json.loads((folder / "request.json").read_text(encoding="utf-8"))
        journal = [] if self.b("REQ-014") else store.journal(folder)
        (folder / "journal.jsonl").unlink(missing_ok=True)
        request = self._request(source, meta.get("args"), meta.get("budget"), journal=journal)
        return self._execute(run_id, folder, store, request, None, "")

    def resume_unfinished(self) -> list[RunSummary]:
        runs = Store(self.broken).runs
        todo = [p.name for p in sorted(runs.iterdir()) if (p / "script.js").is_file()
                and not (p / "result.json").exists()] if runs.is_dir() else []
        return [self.resume(run_id) for run_id in todo]

    def _execute(self, run_id, folder, store, request, on_event, warn) -> RunSummary:
        records: dict[int, dict] = {}
        view = {"run_id": run_id, "phases": [], "logs": [], "tokens": 0, "agents": records}
        board = None if self.b("REQ-024") else Kanban(run_id)

        def event(ev: dict) -> None:
            if ev["kind"] == "phase":
                view["phases"].append(ev["title"])
            elif ev["kind"] == "log":
                view["logs"].append(ev["message"])
            else:
                rec = records.setdefault(ev["index"], {"label": ev["label"], "phase": ev.get("phase")})
                rec.update(status=ev["status"], error=ev.get("error"))
                view["tokens"] += ev.get("tokens") or 0
                if board:
                    board.agent(ev["index"], ev["label"], ev["status"])
            if on_event:
                on_event(view)

        drive = Drive(self.root, self.host, request, self.broken, event,
                      lambda entry: store.append(folder / "journal.jsonl", entry))
        ACTIVE[run_id] = drive
        try:
            done = drive.run()
        finally:
            ACTIVE.pop(run_id, None)
            if board:
                board.close()
        if request.get("agentLimit") and done.get("dropped"):
            drive.notes.append("cut to %d agents: dropped %d agent calls (no answer to the size question)"
                               % (request["agentLimit"], done["dropped"]))
        if not warn and view["tokens"] > LARGE_TOKENS and not self.b("REQ-022"):
            warn = "large workflow: %s tokens spent" % tokens(view["tokens"])
        summary = self._finish(run_id, folder, store, done, records, drive.notes, warn)
        if on_event:
            on_event(view, True)
        return summary

    def _finish(self, run_id, folder, store, done, records, notes, warn) -> RunSummary:
        status = {"completed": "done", "stopped": "stopped"}.get(done.get("status"), "failed")
        result = {"run_id": run_id, "status": status, "result": done.get("value"), "error": done.get("error"),
                  "errors": {r["label"]: r["error"] for r in records.values() if r.get("error")},
                  "notes": notes}
        if not self.b("REQ-037"):
            result["mermaid"] = mermaid(records)
        store.touch_journal(folder)
        result_path = store.write(folder / "result.json", json.dumps(result, indent=1, default=str))
        preview = json.dumps(done.get("value"), default=str)
        lines = ["workflow %s %s" % (run_id, status)]
        lines += ["error: %s" % str(done.get("error"))[:500]] if done.get("error") else []
        lines += [n for n in notes[:5]] + ([warn] if warn else [])
        lines.append("value: %s" % (preview if self.b("REQ-035") else SECRET.sub("sk-***", preview[:1500])))
        lines += ["result: %s" % result_path, "journal: %s" % (folder / "journal.jsonl")]
        return RunSummary(run_id, status, "\n".join(lines), result_path, folder / "journal.jsonl")


def mermaid(records: dict) -> str:
    phases: list = []
    for rec in records.values():
        if rec.get("phase") not in phases:
            phases.append(rec.get("phase"))
    lines = ["flowchart TD"]
    for n, phase in enumerate(phases):
        lines.append('  subgraph p%d["%s"]' % (n, phase or "run"))
        for index, rec in sorted(records.items()):
            if rec.get("phase") == phase:
                mark = " null" if rec.get("status") in ("failed", "skipped") else ""
                lines.append('    a%d["%s%s"]' % (index, rec["label"], mark))
        lines.append("  end")
    lines += ["  p%d --> p%d" % (n, n + 1) for n in range(len(phases) - 1)]
    return "\n".join(lines)
