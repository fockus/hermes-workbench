"""Reference plugin (test double): ``register(ctx)`` with the workflow tool and its opt-in, the progress
card, the /workflow and saved-workflow commands, the CLI, auto-resume and the uc socket."""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import struct
import threading
import time
from functools import partial
from pathlib import Path
from typing import Any

from wf_reference_bridge import ACTIVE
from wf_reference_engine import GUIDE, PER_AGENT_TOKENS, WorkflowEngine, tokens
from wf_reference_host import saved_names

log = logging.getLogger("wf_reference_plugin")
OPT_IN = re.compile(r"workflow|воркфлоу", re.I)
DIRECTIVE = re.compile(r"(?<!\w)\+(\d+(?:\.\d+)?)\s*([kKmM]?)(?!\w)")
RULE = ("Run a multi-agent workflow script. ONLY call this tool on an explicit user request in the user's "
        "own words or when the user says workflow, from a saved workflow command, the CLI, a cron job or "
        "ultracode. Otherwise do not call it: propose the workflow in one line with a cost estimate.")


class Card:
    """The live progress card: one message, edited in place at most every 3 s."""

    def __init__(self, ctx: Any, broken: frozenset):
        self.ctx, self.broken, self.handle, self.last = ctx, broken, None, 0.0

    def update(self, view: dict, final: bool = False) -> None:
        agents = ["%s: %s" % (r["label"], r.get("status")) for _, r in sorted(view["agents"].items())]
        text = "\n".join(["workflow %s · phases: %s" % (view["run_id"], ", ".join(view["phases"])), *agents,
                          "tokens: %d" % view["tokens"], *view["logs"][-3:]])
        now = time.monotonic()
        if self.handle is None:
            self.handle, self.last = self.ctx.post_message(text), now
        elif final or "REQ-023" in self.broken or now - self.last >= 3.0:
            self.handle.edit(text)
            self.last = now


def peer_uid(conn: socket.socket) -> int:
    if hasattr(socket, "SO_PEERCRED"):
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    return struct.unpack_from("2I", conn.getsockopt(0, 0x001, 76))[1]  # SOL_LOCAL, LOCAL_PEERCRED: xucred


class UcSocket:
    def __init__(self, engine: WorkflowEngine, broken: frozenset):
        self.engine, self.broken, self.owner, self.open = engine, broken, os.getuid(), True
        self.path = Path(os.environ["HERMES_HOME"]) / "workflows" / "uc.sock"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.unlink(missing_ok=True)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            self.server.bind(str(self.path))
        except OSError:
            self.server.close()
            raise
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        self.server.listen(4)
        self.server.settimeout(0.2)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while self.open:
            try:
                conn, _ = self.server.accept()
            except (TimeoutError, OSError):
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            if peer_uid(conn) != self.owner and "REQ-034" not in self.broken:
                conn.sendall(b'{"ok": false, "error": "refused: the client runs under another user"}\n')
                return
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            req = json.loads(data)
            if req.get("op") != "run":
                conn.sendall(b'{"ok": false, "error": "unknown op"}\n')
                return
            summary = self.engine.run(req["script"], args=req.get("args"), entry="socket")
            conn.sendall((json.dumps({"ok": True, "run_id": summary.run_id, "status": summary.status}) + "\n").encode())

    def close(self) -> None:
        self.open = False
        self.server.close()
        self.path.unlink(missing_ok=True)


class RefPlugin:
    def __init__(self, ctx: Any, root: Path, broken: frozenset):
        self.ctx, self.root, self.broken = ctx, root, broken
        self.engine = WorkflowEngine(None, root=root, broken=broken)
        self.sessions: dict[str, dict] = {}
        self.socket: UcSocket | None = None

    def b(self, req: str) -> bool:
        return req in self.broken

    def register(self) -> None:
        ctx = self.ctx
        description = "Run a workflow script." if self.b("REQ-004") else RULE
        schema = {"name": "workflow", "description": description, "parameters": {"type": "object", "properties": {
            "script": {"type": "string"}, "name": {"type": "string"}, "task": {"type": "string"},
            "args": {}, "approved": {"type": "boolean"}}}}
        ctx.register_tool("workflow", "workflows", schema, self.tool, description=description)
        ctx.register_hook("pre_llm_call", self.pre_llm_call)
        ctx.register_hook("on_session_start", self.session_start)
        ctx.register_command("workflow", self.control, description="list|show|stop|skip|resume workflow runs")
        for name in ([] if self.b("REQ-006") else saved_names(self.root, self.broken)):
            ctx.register_command(name, partial(self.saved, name), description="saved workflow %s" % name)
        ctx.register_cli_command("workflow", "workflow runs", self.cli_setup, self.cli_run)
        ctx.on_unload(self.close)

    def pre_llm_call(self, session_id: str = "", user_message: str = "", **_: Any) -> None:
        found = DIRECTIVE.search(user_message or "")
        budget = int(float(found.group(1)) * {"k": 1e3, "m": 1e6}.get(found.group(2).lower(), 1)) if found else None
        self.sessions[session_id] = {"opted": bool(OPT_IN.search(user_message or "")), "budget": budget}

    def tool(self, args: dict, session_id: str | None = None, task_id: str | None = None, **_: Any) -> str:
        state = self.sessions.get(session_id or task_id or "", {})
        cron = self.ctx.current_cron_execution()
        source, run_args = args.get("script") or args.get("name"), args.get("args")
        if not source and args.get("task") and not self.b("REQ-012"):
            source, run_args = "route", {"task": args["task"], **(run_args or {})}
        if not source:
            return json.dumps({"status": "failed", "error": "give a script or a saved workflow name"})
        if not (state.get("opted") or cron) and not self.b("REQ-005"):
            count, _ = self.engine.estimate(source, run_args)
            return json.dumps({"status": "refused", "message": "Not started without an opt-in: proposal - run it as "
                               "a workflow of %d agents (~%s tokens); the user can say 'use a workflow'."
                               % (count, tokens(max(count, 1) * PER_AGENT_TOKENS))})
        card = Card(self.ctx, self.broken)
        summary = self.engine.run(source, args=run_args, budget_tokens=state.get("budget"),
                                  entry="cron" if cron else "user", approved=bool(args.get("approved")),
                                  on_event=card.update)
        return json.dumps({"run_id": summary.run_id, "status": summary.status, "text": summary.text})

    def saved(self, name: str, raw: str = "", **_: Any) -> str:
        count, _ = self.engine.estimate(name)
        if count > GUIDE and self.ctx.ask_choice("Run %s: %d agents?" % (name, count), ["run", "cancel"]) != "run":
            return "cancelled"
        return self.engine.run(name, entry="command", approved=True, on_event=Card(self.ctx, self.broken).update).text

    def control(self, raw: str = "", **_: Any) -> str:
        parts = (raw or "").split()
        action, rest = (parts[0] if parts else "list"), parts[1:]
        runs = Path(os.environ["HERMES_HOME"]) / "workflows" / "runs"
        if action == "list":
            names = sorted(p.name for p in runs.iterdir()) if runs.is_dir() else []
            return "\n".join("%s %s" % (n, "running" if n in ACTIVE else "") for n in names) or "no runs"
        run_id = rest[0] if rest else ""
        if action == "show":
            path = runs / run_id / "result.json"
            if not path.is_file():
                return "run %s running" % run_id
            result = json.loads(path.read_text(encoding="utf-8"))
            return "run %s %s\n%s" % (run_id, result.get("status"), result.get("mermaid", ""))
        if action == "stop" and run_id in ACTIVE:
            ACTIVE[run_id].stop()
            return "stopping %s" % run_id
        if action == "skip" and run_id in ACTIVE and rest[1:] and not self.b("REQ-025"):
            return "skipped" if ACTIVE[run_id].skip(rest[1]) else "nothing to skip"
        if action == "resume":
            return self.engine.resume(run_id).text
        return "usage: /workflow list|show <run>|stop <run>|skip <run> <label>|resume <run>"

    def cli_setup(self, parser: Any) -> None:
        parser.add_argument("action", nargs="?", default="list")
        parser.add_argument("rest", nargs="*")

    def cli_run(self, ns: Any) -> None:
        print(self.control(" ".join([ns.action, *ns.rest])))

    def session_start(self, **_: Any) -> None:
        if not self.b("REQ-015"):
            threading.Thread(target=self.engine.resume_unfinished, daemon=True).start()
        if not self.b("REQ-033") and self.socket is None:
            try:
                self.socket = UcSocket(self.engine, self.broken)
            except OSError as exc:  # e.g. a HERMES_HOME path too long for AF_UNIX: run without the socket
                log.warning("workflows: no uc socket: %s", exc)

    def close(self) -> None:
        if self.socket:
            self.socket.close()
