"""A scripted ``AgentHost`` (workflows.engine): answers by label, records every call. Named wf_fakes, not
fakes: tests/ folders are on sys.path, so a bare ``fakes`` would collide across plugins."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class ScriptedHost:
    """``answers[label]`` is the spawn result; ``scripts[name]`` the source ``load`` returns; ``on_spawn(req)``
    runs inside spawn before it answers (to hold or crash a run)."""

    def __init__(self, answers: dict | None = None, scripts: dict | None = None,
                 on_spawn: Callable[[dict], None] | None = None):
        self.answers, self.scripts, self.on_spawn = dict(answers or {}), dict(scripts or {}), on_spawn
        self.spawns: list[dict] = []
        self.aborts: list[str] = []
        self.loads: list[Any] = []
        self.lock = threading.Lock()

    def spawn(self, req: dict) -> dict:
        with self.lock:
            self.spawns.append(dict(req))
            n = len(self.spawns)
        if self.on_spawn:
            self.on_spawn(req)
        return {"tokens": 1, **self.answers.get(req.get("label"), {"ok": True, "text": "answer-%d" % n})}

    def abort(self, agent_id: str) -> None:
        self.aborts.append(agent_id)

    def resume(self, agent_id: str, prompt: str) -> dict:
        return {"ok": True, "text": "resumed %s" % agent_id}

    def gate(self, command: str, cwd: str | None = None) -> dict:
        return {"ok": True, "output": ""}

    def load(self, ref: Any) -> dict:
        self.loads.append(ref)
        name = ref.get("name") if isinstance(ref, dict) else ref
        source = self.scripts.get(name)
        return {"ok": True, "script": source} if source else {"ok": False, "message": "no workflow %s" % name}


@dataclass(frozen=True)
class ApiResult:  # subagents.api.AgentResult's fields
    line: str
    status: str
    step_file: Path | None
    subagent_id: str | None


class FakeApi:
    """A ``subagents.api.SubagentsAPI`` double for ``HermesAgentHost(api=fake.factory)``: ``factory(cwd)`` returns
    it, ``spawn`` records its call and answers ``behave(prompt, kw) -> (status, text)`` (default ``done``)."""

    def __init__(self, folder: Path, behave: Callable[[str, dict], tuple[str, str]] | None = None):
        self.folder, self.behave = folder, behave
        self.calls: list[dict] = []
        self.cwds: list = []
        self.lock = threading.Lock()

    def factory(self, cwd: Any) -> "FakeApi":
        self.cwds.append(cwd)
        return self

    def spawn(self, agent_type: str, prompt: str, **kw: Any) -> ApiResult:
        with self.lock:
            self.calls.append({"agent_type": agent_type, "prompt": prompt, **kw})
            n = len(self.calls)
        status, text = self.behave(prompt, kw) if self.behave else ("done", "answer %d" % n)
        self.folder.mkdir(parents=True, exist_ok=True)
        step = self.folder / ("step-%d.md" % n)
        step.write_text("## Summary\nshort\n\n## Full answer\n%s\n" % text, encoding="utf-8")
        return ApiResult(text.splitlines()[0] if text else "", status, step, "sa-%d" % n)

    def with_prompt(self, needle: str) -> list[dict]:
        return [c for c in self.calls if needle in c["prompt"]]
