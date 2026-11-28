"""The step contract every caller shares (design.md § Interfaces): StepSpec in, StepResult out,
through a HarnessRunner; `Runner` is its implementation. ultracode, workflow-engine and
hermes-subagents import these types."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

HARNESSES = ("claude-code", "codex", "pi")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
RISKS = ("low", "medium", "high")


@dataclass(frozen=True)
class StepSpec:
    task_id: str
    role: str
    harness: Literal["claude-code", "codex", "pi"]
    model: str | None
    effort: str | None  # low | medium | high | xhigh | max, mapped per harness
    prompt: str
    agent_type: str | None  # Memory Bank agent prompt to append
    output_schema: dict | None
    step_file: Path
    cwd: Path  # project tree or run worktree
    mb_path: Path
    read_only: bool  # enforced denial, not a hint
    # Codex sandbox network; None (the default, also when omitted) is on (REQ-014, AGR-026); keyword-only
    network: bool | None = dataclasses.field(default=None, kw_only=True)
    idle_timeout: int | None
    hard_timeout: int | None
    session_id: str | None  # resume
    lane: str
    risk: Literal["low", "medium", "high"]

    def __post_init__(self):
        for field, value, allowed in (("harness", self.harness, HARNESSES), ("risk", self.risk, RISKS),
                                      ("effort", self.effort, (None, *EFFORTS))):
            if value not in allowed:
                raise ValueError("StepSpec.%s %r is not one of %s" % (field, value, allowed))


@dataclass(frozen=True)
class StepResult:
    reply: str
    step_file: Path
    session_id: str
    harness: str
    model: str  # actually used
    effort: str | None  # actually used
    auth_method: str  # subscription login or api
    structured: dict | None
    schema_errors: tuple[str, ...]
    tokens: int | None
    fallback_used: str | None
    exit_status: int


@runtime_checkable
class HarnessRunner(Protocol):
    def run_step(self, step: StepSpec) -> StepResult: ...

    def send(self, task_id: str, text: str, mode: Literal["steer", "queue", "interrupt"]) -> None: ...

    def stop(self, task_id: str) -> None: ...

    def resume(self, task_id: str) -> StepResult: ...


def __getattr__(name: str):
    if name == "Runner":  # the facade lives in runner.py, which imports this module
        from .runner import Runner

        return Runner
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
