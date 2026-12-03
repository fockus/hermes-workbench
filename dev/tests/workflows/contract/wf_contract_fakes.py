"""Test doubles the workflow-engine checks drive the plugin with: an ``AgentHost``, the
hermes-subagents API and harness-runner. They stand in for external boundaries only."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

NUMERIC = ("number", "integer")


class Synth:
    """Answers a JSON Schema: numbers from ``scores`` in order, strings ``DRAFT-<k>``, enums first."""

    def __init__(self, scores: list | None = None):
        self.scores = list(scores or [])
        self.used = 0

    def value(self, schema: Any, k: int) -> Any:
        if not isinstance(schema, dict):
            return "DRAFT-%d" % k
        if schema.get("enum"):
            return schema["enum"][0]
        kind = schema.get("type")
        kind = kind[0] if isinstance(kind, list) else kind
        if kind == "object" or "properties" in schema:
            return {name: self.value(sub, k) for name, sub in (schema.get("properties") or {}).items()}
        if kind == "array":
            return [self.value(schema.get("items", {}), k)]
        if kind in NUMERIC:
            value = self.scores[min(self.used, len(self.scores) - 1)] if self.scores else 1
            self.used += 1
            return value
        if kind == "boolean":
            return True
        return "DRAFT-%d" % k


def has_numeric(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return False
    if schema.get("type") in NUMERIC:
        return True
    return any(has_numeric(s) for s in (schema.get("properties") or {}).values()) or \
        has_numeric(schema.get("items"))


def enums(schema: Any) -> list:
    if not isinstance(schema, dict):
        return []
    found = list(schema.get("enum") or [])
    for sub in (schema.get("properties") or {}).values():
        found += enums(sub)
    return found + enums(schema.get("items"))


class FakeHost:
    """An ``AgentHost``: records every call; ``answers[label]`` is a result dict or ``fn(req)``."""

    def __init__(self, answers: dict | None = None, scores: list | None = None, delay: float = 0.0,
                 scripts: dict | None = None, on_spawn: Callable | None = None):
        self.answers, self.delay, self.on_spawn = dict(answers or {}), delay, on_spawn
        self.synth, self.scripts = Synth(scores), dict(scripts or {})
        self.spawns: list[dict] = []
        self.resumes: list = []
        self.gates: list = []
        self.aborts: list = []
        self.loads: list = []
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def labels(self) -> list:
        return [r.get("label") for r in self.spawns]

    def spawn(self, req: dict) -> dict:
        with self.lock:
            self.spawns.append(dict(req))
            k = len(self.spawns)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.on_spawn:
                self.on_spawn(req)
            answer = self.answers.get(req.get("label"))
            answer = answer(req) if callable(answer) else answer
            if answer is None:
                with self.lock:
                    text = (json.dumps(self.synth.value(req["schema"], k)) if req.get("schema")
                            else "DRAFT-%d" % k)
                answer = {"ok": True, "text": text}
            return {"tokens": 10, **answer}
        finally:
            with self.lock:
                self.active -= 1

    def abort(self, agent_id: str) -> None:
        self.aborts.append(agent_id)

    def resume(self, agent_id: str, prompt: str) -> dict:
        self.resumes.append((agent_id, prompt))
        return {"ok": True, "text": "resumed", "tokens": 1}

    def gate(self, command: str, cwd: str | None = None) -> dict:
        self.gates.append((command, cwd))
        return {"ok": True, "output": ""}

    def load(self, ref: Any) -> dict:
        self.loads.append(ref)
        name = ref.get("name") if isinstance(ref, dict) else ref
        source = self.scripts.get(name)
        return {"ok": True, "script": source} if source else {"ok": False, "message": "unknown %s" % name}


# ── hermes-subagents API ────────────────────────────────────────────────────


@dataclass(frozen=True)
class AgentResult:
    line: str
    status: str
    step_file: Path | None
    subagent_id: str | None


class FakeSubagents:
    """``subagents.api`` with a recording ``SubagentsAPI``; ``behave(prompt, kw)`` returns
    ``(status, text)`` or raises. ``kw['cwd']`` is the child's workspace, routed like the real
    ``SubagentsAPI.spawn``: the ``SubagentsAPI(cwd=)`` callable only for a harness-prefixed model; a
    Hermes child (stock ``delegate_task``) is never handed a cwd and works in the process cwd."""

    def __init__(self, folder: Path, behave: Callable | None = None):
        self.folder, self.behave = folder, behave
        self.calls: list[dict] = []
        self.sends: list = []
        self.lock = threading.Lock()

    def install(self, monkeypatch) -> "FakeSubagents":
        fake, outer = types.ModuleType("subagents.api"), self

        class SubagentsAPI:
            def __init__(self, *, cwd: Callable[[], str] | None = None, **_: Any):
                self.cwd = cwd

            def spawn(self, agent_type: str, prompt: str, **kw: Any) -> AgentResult:
                harness = str(kw.get("model") or "").lower().startswith(("claude-code:", "codex:", "pi:"))
                kw["cwd"] = self.cwd() if (self.cwd and harness) else os.getcwd()
                routed = harness and getattr(sys.modules.get("harnessrunner"), "IS_FAKE", False)
                return outer.harness(agent_type, prompt, kw) if routed else outer.spawn(agent_type, prompt, **kw)

            def send(self, to: str, text: str, sender: str = "workflows") -> None:
                outer.sends.append((to, text, sender))

            def status(self, root_task: str | None = None) -> list:
                return []

            def limiter(self) -> Any:
                return types.SimpleNamespace(acquire=lambda *a, **k: "running", release=lambda *a: [])

        fake.SubagentsAPI, fake.AgentResult = SubagentsAPI, AgentResult
        package = types.ModuleType("subagents")
        package.__path__ = []
        package.api = fake
        monkeypatch.setitem(sys.modules, "subagents", package)
        monkeypatch.setitem(sys.modules, "subagents.api", fake)
        return self

    def spawn(self, agent_type: str, prompt: str, **kw: Any) -> AgentResult:
        with self.lock:
            self.calls.append({"agent_type": agent_type, "prompt": prompt, **kw})
            n = len(self.calls)
        status, text = self.behave(prompt, kw) if self.behave else ("done", "ok %d" % n)
        self.folder.mkdir(parents=True, exist_ok=True)
        step = self.folder / ("step-%d.md" % n)
        step.write_text("## Summary\n%s\n" % text, encoding="utf-8")
        return AgentResult(text.splitlines()[0] if text else "", status, step, "sa-%d" % n)

    def harness(self, agent_type: str, prompt: str, kw: dict) -> AgentResult:
        """A harness-prefixed model passes through to the ``fake_harnessrunner`` double like
        ``SubagentsAPI._harness`` (REQ-032, AGR-073), never as a Hermes child; never a real runner."""
        module = sys.modules["harnessrunner"]
        harness, model = str(kw["model"]).split(":", 1)
        cwd = Path(kw["cwd"])
        spec = module.StepSpec(task_id="api-h", role=agent_type, harness=harness.lower(), model=model or None,
                               effort=kw.get("effort"), prompt=prompt, agent_type=None, output_schema=kw.get("schema"),
                               step_file=self.folder / "harness.md", cwd=cwd, mb_path=cwd / ".memory-bank",
                               read_only=False, idle_timeout=None, hard_timeout=None, session_id=None,
                               lane=kw.get("root_task") or "subagents", risk="medium")
        result = module.Runner().run_step(spec)
        ok = getattr(result, "exit_status", getattr(result, "exit_code", 1)) == 0 and not result.schema_errors
        self.folder.mkdir(parents=True, exist_ok=True)
        step = self.folder / ("harness-%s.md" % result.session_id)
        step.write_text("## Summary\n%s\n" % result.reply, encoding="utf-8")
        return AgentResult(result.reply, "done" if ok else "failed", step, result.session_id)

    def prompts(self) -> list[str]:
        return [c["prompt"] for c in self.calls]

    def with_prompt(self, needle: str) -> list[dict]:
        return [c for c in self.calls if needle in c["prompt"]]


def fake_harnessrunner(monkeypatch) -> list:
    """A ``harnessrunner`` module whose every class and call is recorded; ``StepSpec`` is the real one."""
    from harnessrunner.api import StepSpec

    calls: list = []

    class Recorder:
        def __init__(self, *a: Any, **kw: Any):
            calls.append(("init", a, kw))

        def __getattr__(self, name: str):
            def method(*a: Any, **kw: Any):
                calls.append((name, a, kw))
                return types.SimpleNamespace(reply="harness ok", text="harness ok", status="done",
                                             structured=None, schema_errors=(), tokens=1,
                                             step_file=None, session_id="h1", exit_code=0)
            return method

    fake = types.ModuleType("harnessrunner")
    fake.HarnessRunner = fake.Runner = Recorder
    fake.IS_FAKE = True
    fake.StepSpec = StepSpec
    monkeypatch.setitem(sys.modules, "harnessrunner", fake)
    monkeypatch.setitem(sys.modules, "harnessrunner.api", fake)
    return calls
