"""Pi adapter (flags and events: harnessrunner/SPIKE.md § Pi; docs/rpc.md of the installed CLI).

`pi -p --mode rpc --session-id <id> [--provider p --model p/id] [--thinking <level>] [--append-system-prompt <file>]`
plus the guard's `--tools` and `--extension pi-guard.ts` (`guard.native_args`): JSONL commands on stdin, events on
stdout. The prompt is the first `prompt` command; a steer is a `steer` command with an id (Pi delivers it after the
current turn's tool calls) whose rpc response `confirm` waits for, so a refusal reaches the sender, and a stop sends
`abort` before the process group is signalled. A new session is pinned with
`--session-id` (Pi creates it in the step cwd), a fix round opens it with `--session`. The work ends at `agent_settled`,
not `agent_end` (a retry or a queued steer can follow that); its reply is the last assistant message, and one
that stopped on an error carries Pi's `errorMessage`, which the profile's limit patterns classify. A schema goes
into the prompt (`schema.apply`); Pi has no sandbox, so `network` is not passed.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Callable

from . import Event, Launch, Plan

ABORT = json.dumps({"type": "abort"})
ERROR_STOPS = ("error", "aborted", "length")  # length: the reply was cut off by the output limit
GROUPS = "pi-groups"  # in the step workdir: the pgid of every bash shell pi-guard.ts let run
STEER_WAIT = 5.0  # seconds a steer waits for Pi's rpc response (Pi answers at once: it only queues the text)
STATE_WAIT = 5.0  # seconds a get_state waits for Pi's rpc response
STATE_ID = re.compile(r"state-[a-f0-9]{32}\Z", re.ASCII)


def _text(message: dict) -> str:
    parts = []
    for block in message.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif isinstance(block, dict) and block.get("type") == "toolCall":
            parts.append("[tool %s]" % block.get("name"))
    return "\n".join(p for p in parts if p)


def _tokens(usage: dict) -> int | None:
    if not isinstance(usage, dict) or not usage:
        return None
    total = usage.get("totalTokens")
    if isinstance(total, (int, float)):
        return int(total)
    return int(usage.get("input") or 0) + int(usage.get("output") or 0)


class _Stream:
    """Parser of one run: the last assistant message and the tokens since the previous `agent_settled`."""

    def __init__(self):
        self.text, self.error, self.tokens = "", False, None
        self.answers: dict[str, dict] = {}  # rpc response by command id (steers)
        self.answered = threading.Condition()
        self.state_pending: dict | None = None  # one get_state rpc at a time
        self.state_used: set[str] = set()  # bounded; an id is never reused, even after a timeout
        self.state_answered = threading.Condition()

    def begin_state(self, request_id: str) -> None:
        if not isinstance(request_id, str) or STATE_ID.fullmatch(request_id) is None:
            raise ValueError("invalid Pi state request id")
        with self.state_answered:
            if self.state_pending is not None:
                raise ValueError("another Pi state request is pending")
            if request_id in self.state_used:
                raise ValueError("Pi state request id was already used")
            if len(self.state_used) >= 4096:
                raise ValueError("too many Pi state requests")
            self.state_used.add(request_id)
            self.state_pending = {"id": request_id, "response": None}

    def end_state(self, request_id: str) -> None:
        with self.state_answered:
            if self.state_pending is not None and self.state_pending.get("id") == request_id:
                self.state_pending = None

    def wait_state(self, request_id: str, timeout: float) -> dict:
        with self.state_answered:
            if not self.state_answered.wait_for(
                    lambda: self.state_pending is not None
                    and self.state_pending.get("id") == request_id
                    and self.state_pending.get("response") is not None, timeout):
                raise ValueError("Pi state request timed out")
            return self.state_pending["response"]

    def __call__(self, line: str) -> Event | None:
        try:
            event = json.loads(line)
        except ValueError:
            return Event("progress", text=line.rstrip("\n")) if line.strip() else None
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if kind == "session":
            return Event("session", event.get("id"), raw=event)
        if kind == "message_end" and (event.get("message") or {}).get("role") == "assistant":
            message = event["message"]
            self.error = message.get("stopReason") in ERROR_STOPS
            error = str(message.get("errorMessage") or "") if self.error else ""  # kept: limits classify it
            self.text = "\n".join(p for p in (_text(message), error) if p)
            used = _tokens(message.get("usage"))
            self.tokens = self.tokens if used is None else (self.tokens or 0) + used
            return Event("progress", text=self.text, raw=event)
        if kind == "response" and event.get("command") == "steer" and isinstance(event.get("id"), str):
            with self.answered:
                self.answers[event["id"]] = event
                self.answered.notify_all()
            refused = event.get("success") is False  # also in the log when it came after `confirm` gave up
            return Event("progress", text="pi refused a steer: %s" % event.get("error", "") if refused else "",
                         raw=event)
        if event.get("command") == "get_state":
            if kind == "response":
                with self.state_answered:
                    pending = self.state_pending
                    if pending is not None and event.get("id") == pending.get("id"):
                        pending["response"] = event
                        self.state_answered.notify_all()
            return Event("rpc_state") if kind == "response" else None
        if kind == "auto_retry_start":
            return Event("progress", text="retry: %s" % event.get("errorMessage", ""), raw=event)
        if kind == "response" and event.get("command") == "prompt" and (event.get("data") or {}).get(
                "disposition") == "handled":  # an extension took the prompt: no run starts, no agent_settled follows
            return Event("result", text="pi handled the prompt without starting a run", is_error=True, raw=event)
        if kind == "response" and event.get("command") == "prompt" and event.get("success") is False:
            return Event("result", text="pi refused the prompt: %s" % event.get("error", ""), is_error=True,
                         raw=event)
        if kind == "agent_settled":
            tokens, self.tokens = self.tokens, None
            return Event("result", text=self.text, tokens=tokens, is_error=self.error or bool(event.get("aborted")),
                         raw=event)
        return Event("progress", raw=event)


class PiAdapter:
    harness = "pi"
    live = True

    def launch(self, plan: Plan) -> Launch:
        session = plan.session_id or str(uuid.uuid4())
        # --session fails when no history matches, so a resume never starts over without the task's context
        argv = [plan.binary, "-p", "--mode", "rpc", *(("--session", session) if plan.session_id
                                                      else ("--session-id", session))]
        if plan.model:  # always provider/id (auth._check_pi): Pi must not pick another provider that has credentials
            argv += ["--provider", plan.model.partition("/")[0], "--model", plan.model]
        if plan.effort:
            argv += ["--thinking", plan.effort]
        if plan.prompt_file:  # Pi appends the file's contents to its own system prompt
            argv += ["--append-system-prompt", str(plan.prompt_file)]
        prompt = json.dumps({"id": "hr-prompt", "type": "prompt", "message": plan.prompt})
        return Launch(argv + list(plan.args), prompt, session, _Stream(), abort=ABORT, groups=plan.workdir / GROUPS)

    def message(self, text: str) -> str:
        return json.dumps({"id": "hr-steer-%s" % uuid.uuid4().hex, "type": "steer", "message": text})

    def get_state(self, launch: Launch, request_id: str,
                  write: Callable[[str], bool]) -> dict:
        stream = launch.parse
        stream.begin_state(request_id)
        try:
            if not write(json.dumps({"id": request_id, "type": "get_state"})):
                raise ValueError("Pi state request was not written")
            answer = stream.wait_state(request_id, STATE_WAIT)
            data = answer.get("data")
            if (answer.get("success") is not True or not isinstance(data, dict)
                    or data.get("sessionId") != launch.session_id):
                raise ValueError("Pi state response did not match this run")
            return answer
        finally:
            stream.end_state(request_id)

    def confirm(self, launch: Launch, line: str, timeout: float = STEER_WAIT) -> str | None:
        """Pi's refusal of the steer `line` written to `launch`'s run; None when it took it, or gave no answer
        within `timeout` (the line is on its stdin; a later refusal still shows in the step's log)."""
        sid, stream = json.loads(line)["id"], launch.parse
        with stream.answered:
            stream.answered.wait_for(lambda: sid in stream.answers, timeout)
            answer = stream.answers.pop(sid, None)
        if answer is None or answer.get("success") is not False:
            return None
        return "pi refused the steer: %s" % answer.get("error", "")


ADAPTER = PiAdapter()
