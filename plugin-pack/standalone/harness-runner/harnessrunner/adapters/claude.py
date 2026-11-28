"""Claude Code adapter (flags and stream: harnessrunner/SPIKE.md § Claude Code).

`claude -p --output-format stream-json --verbose --input-format stream-json`: the prompt is the first
user message on stdin, which stays open so a steer becomes the next turn; every turn ends with a
`result` event. A new session is pinned with `--session-id`, a fix round uses `--resume`.
"""

from __future__ import annotations

import json
import uuid

from . import Event, Launch, Plan

HEADLESS = ["-p", "--output-format", "stream-json", "--verbose", "--input-format", "stream-json"]
TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _content_text(message: dict) -> str:
    parts = []
    for block in message.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif block.get("type") == "tool_use":
            parts.append("[tool %s]" % block.get("name"))
    return "\n".join(p for p in parts if p)


def parse(line: str) -> Event | None:
    try:
        event = json.loads(line)
    except ValueError:
        return Event("progress", text=line.rstrip("\n")) if line.strip() else None
    if not isinstance(event, dict):
        return None
    sid, kind = event.get("session_id"), event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        return Event("session", sid, model=event.get("model"), raw=event)
    if kind == "result":
        usage = event.get("usage") or {}
        tokens = sum(int(usage.get(k) or 0) for k in TOKEN_KEYS) if usage else None
        structured = event.get("structured_output")
        return Event("result", sid, text=str(event.get("result") or ""), tokens=tokens,
                     is_error=bool(event.get("is_error")),
                     structured=structured if isinstance(structured, dict) else None, raw=event)
    if kind == "rate_limit_event":  # sent on every run; only "rejected" is a limit (SPIKE.md)
        info = event.get("rate_limit_info") or {}
        if info.get("status") == "rejected":
            resets = info.get("resetsAt")
            return Event("limit", sid, resets_at=float(resets) if isinstance(resets, (int, float)) else None,
                         raw=event)
    if kind == "assistant":
        return Event("progress", sid, text=_content_text(event.get("message") or {}), raw=event)
    return Event("progress", sid, raw=event)


class ClaudeAdapter:
    harness = "claude-code"
    live = True

    def launch(self, plan: Plan) -> Launch:
        pinned = None if plan.session_id else str(uuid.uuid4())
        argv = [plan.binary, *HEADLESS]
        argv += ["--resume", plan.session_id] if plan.session_id else ["--session-id", pinned]
        if plan.model:
            argv += ["--model", plan.model]
        if plan.effort:
            argv += ["--effort", plan.effort]
        if plan.prompt_file:  # the flag the prompt_append capability checks against --help (the -file one is hidden)
            argv += ["--append-system-prompt", plan.prompt_file.read_text()]
        return Launch(argv + list(plan.args), self.message(plan.prompt), plan.session_id or pinned, parse)

    def message(self, text: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user", "content": text}})


ADAPTER = ClaudeAdapter()
