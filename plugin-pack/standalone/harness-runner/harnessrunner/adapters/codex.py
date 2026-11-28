"""Codex adapter (flags and events: harnessrunner/SPIKE.md § Codex).

`codex exec --json -C <cwd> -s <sandbox> -o <file> [-m] [-c model_reasoning_effort=…] "<prompt>"`;
a fix round or a queued message is `codex exec resume <thread_id> --json … -- "<text>"`, which has no
`-s`/`-C`, so the sandbox goes in as `-c sandbox_mode=…` and the process runs in the step cwd.
Network is set explicitly in both: on unless the step sets `network: false` (REQ-014, AGR-026). Codex refuses a cwd
outside a git repo, so such a step gets `--skip-git-repo-check` (both commands have it). Codex has no live
input, so the runner queues sent text and delivers it through a resume (`live = False`). The MB agent
prompt goes in as `-c developer_instructions=<TOML string>` (a JSON string is a valid TOML basic string).
"""

from __future__ import annotations

import json
from pathlib import Path

from ..ucbridge import RELAY
from . import Event, Launch, Plan

NETWORK_KEY = "sandbox_workspace_write.network_access"


class _Stream:
    """Parser of one run: the reply is the `-o` file, else the last agent message."""

    def __init__(self, last_message: Path):
        self.last_message = last_message
        self.text = ""

    def __call__(self, line: str) -> Event | None:
        try:
            event = json.loads(line)
        except ValueError:
            return Event("progress", text=line.rstrip("\n")) if line.strip() else None
        if not isinstance(event, dict):
            return None
        kind, item = event.get("type"), event.get("item") or {}
        if kind == "thread.started":
            return Event("session", event.get("thread_id"), raw=event)
        if kind == "item.completed" and item.get("type") == "agent_message":
            self.text = str(item.get("text") or "")
            return Event("progress", text=self.text, raw=event)
        if kind in ("item.started", "item.completed") and item.get("type") == "command_execution":
            text = "[command] %s" % item.get("command", "")
            relays = [line for line in str(item.get("aggregated_output") or "").splitlines()
                      if kind == "item.completed" and line.startswith(RELAY + " ")]
            # `uc` in Codex's sandbox cannot write the run dir or the board: the runner delivers what it printed
            return Event("uc", text=text, raw={"relay": relays}) if relays else Event("progress", text=text, raw=event)
        if kind == "turn.completed":
            usage = event.get("usage") or {}
            tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0) if usage else None
            return Event("result", text=self._reply(), tokens=tokens, raw=event)
        if kind == "turn.failed":
            return Event("result", text=str((event.get("error") or {}).get("message") or "turn failed"),
                         is_error=True, raw=event)
        if kind == "error":
            return Event("progress", text=str(event.get("message") or ""), raw=event)
        return Event("progress", raw=event)

    def _reply(self) -> str:
        try:
            return self.last_message.read_text() or self.text
        except OSError:
            return self.text


def _in_git(cwd: Path | None) -> bool:
    """Inside a git work tree, found the way git finds it: a `.git` in the directory or one above it."""
    path = Path(cwd or Path.cwd()).resolve()
    return any((parent / ".git").exists() for parent in (path, *path.parents))


class CodexAdapter:
    harness = "codex"
    live = False

    def launch(self, plan: Plan) -> Launch:
        last_message = plan.workdir / "last-message.txt"
        last_message.unlink(missing_ok=True)
        sandbox = "read-only" if plan.read_only else "workspace-write"
        common = ["--json", "-o", str(last_message)]
        if not _in_git(plan.cwd):
            common.append("--skip-git-repo-check")
        if plan.model:
            common += ["-m", plan.model]
        if plan.effort:
            common += ["-c", "model_reasoning_effort=%s" % plan.effort]
        if plan.prompt_file:  # appended to the developer message; base instructions stay Codex's own
            text = plan.prompt_file.read_text()
            common += ["-c", "developer_instructions=%s" % json.dumps(text, ensure_ascii=False)]
        common += ["-c", "%s=%s" % (NETWORK_KEY, "true" if plan.network else "false"), *plan.args]
        if plan.session_id:
            argv = [plan.binary, "exec", "resume", plan.session_id, *common, "-c", "sandbox_mode=%s" % sandbox]
        else:
            argv = [plan.binary, "exec", *common, "-s", sandbox]
            argv += ["-C", str(plan.cwd)] if plan.cwd else []
        return Launch(argv + ["--", plan.prompt], None, plan.session_id, _Stream(last_message))

    def message(self, text: str) -> str:
        return text


ADAPTER = CodexAdapter()
