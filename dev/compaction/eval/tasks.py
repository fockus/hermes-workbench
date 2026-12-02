"""Scripted tasks run with and without compaction (REQ-017, second half; design C7).

Each task runs in-process in a Hermes ``AIAgent`` over its own temporary work folder:

- with compaction: the quality engine, selected through Hermes's own engine hook (patched for the
  agent's construction only, never through the config), on a ``TASK_CONTEXT_LENGTH`` window so the
  task compacts while it runs;
- without: the same agent with compaction off.

The outcome is the task's own check on its folder, so the two runs are graded alike. The model is
the configured main model unless ``agent_kwargs`` name another route.
"""
from __future__ import annotations

import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from compaction.plugin import engine

# A window small enough that a task of a few large reads compacts, at least 4x the 3200-token tail.
TASK_CONTEXT_LENGTH = 16_000
MAX_ITERATIONS = 30
_FILLER = "".join("log line %04d: nothing to report\n" % i for i in range(200))  # ~7000 chars, ~1750 tokens


@dataclass(frozen=True)
class ScriptedTask:
    """``prompt`` with ``{workdir}`` for the folder; ``files`` seed it; ``expected`` are (path, text) pairs."""

    name: str
    prompt: str
    files: tuple[tuple[str, str], ...]
    expected: tuple[tuple[str, str], ...]

    def passed(self, workdir: Path) -> bool:
        """Every expected text is in its file at the end of the run."""
        for rel, text in self.expected:
            path = workdir / rel
            if not path.is_file() or text not in path.read_text(errors="replace"):
                return False
        return True


def _logs(codes: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """Chained logs: each names the next on its ``NEXT:`` line, so even a model that reads in parallel bursts
    reads them one call at a time and its context crosses the window (I-040: a burst is spilled to disk
    whole by Hermes's per-turn budget and never compacts)."""
    nexts = ["part%d.log" % i for i in range(2, len(codes) + 1)] + ["none"]
    return tuple(("part%d.log" % i, "CODE: %s\nNEXT: %s\n%s" % (code, nxt, _FILLER))
                 for i, (code, nxt) in enumerate(zip(codes, nexts), 1))


_CHAIN = ("Each log names the next one to read on its NEXT: line; follow the chain until a log says NEXT: none")


TASKS = (
    ScriptedTask(
        "collect-codes",
        "Read {workdir}/part1.log. " + _CHAIN + ". Each starts with a 'CODE:' line. When all are read, "
        "write {workdir}/codes.txt with the eight codes in file order, one per line.",
        _logs(tuple("K7-%02d" % i for i in range(1, 9))),
        (("codes.txt", "\n".join("K7-%02d" % i for i in range(1, 9))),),
    ),
    ScriptedTask(
        "keep-the-constraint",
        "In {workdir}, settings.ini sets the port. Constraint for this whole task: the port must stay "
        "unchanged. Read settings.ini and part1.log. " + _CHAIN + ". Then write {workdir}/report.txt with the "
        "line 'port=<the port from settings.ini>' followed by the eight codes, one per line.",
        (("settings.ini", "[server]\nport=8123\n"),) + _logs(tuple("Q-%d" % i for i in range(1, 9))),
        (("report.txt", "port=8123\n" + "\n".join("Q-%d" % i for i in range(1, 9))), ("settings.ini", "port=8123")),
    ),
)


def _use_quality_engine(agent: Any, quality: Any) -> None:
    """The window ``_build_context_engine`` set from the model, shrunk so the task compacts."""
    quality.update_model(model=agent.model, context_length=TASK_CONTEXT_LENGTH, base_url=agent.base_url,
                         api_key=getattr(agent, "api_key", ""), provider=agent.provider, api_mode=agent.api_mode)


def run_task(task: ScriptedTask, compaction: bool, **agent_kwargs: Any) -> dict[str, Any]:
    """``{"passed", "compactions", "api_calls"}`` of one in-process run of ``task``."""
    from run_agent import AIAgent

    quality = engine.new_engine().clone_for_agent() if compaction else None
    with tempfile.TemporaryDirectory(prefix="cq-task-") as tmp:
        workdir = Path(tmp)
        for rel, text in task.files:
            (workdir / rel).write_text(text)
        options = dict(enabled_toolsets=["file"], max_iterations=MAX_ITERATIONS, quiet_mode=True,
                       skip_context_files=True, skip_memory=True, skip_background_review=True,
                       save_trajectories=False, platform="cli", cwd=str(workdir),
                       session_id="cq-task-%s" % uuid.uuid4().hex[:12])
        options.update(agent_kwargs)
        # ponytail: patches Hermes's engine selection for this construction only; use a public
        # engine parameter of AIAgent if Hermes adds one.
        with mock.patch("agent.agent_init._select_context_engine", return_value=quality):
            agent = AIAgent(**options)
        if quality is not None:
            _use_quality_engine(agent, quality)
        agent.compression_enabled = compaction
        result = agent.run_conversation(task.prompt.format(workdir=workdir), conversation_history=[])
        return {"passed": task.passed(workdir),
                "compactions": quality.compression_count if quality is not None else 0,
                "api_calls": int(result.get("api_calls") or 0)}
