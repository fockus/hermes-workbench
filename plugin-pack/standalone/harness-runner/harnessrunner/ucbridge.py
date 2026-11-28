"""The `uc` command inside a harness step (REQ-021), run by `scripts/uc` as a file with the runner's interpreter.

`uc ask|note|send <text>` adds a kanban comment to the step's task, `uc fail <reason>` records the reason in the
step's run dir (the runner then fails the step with it) and comments it too, and `uc mcp` serves the same four
operations as an MCP server over stdio (JSON-RPC 2.0, newline-delimited). Every comment is marked as a message from
the harness that grants nothing: it is text on the board, never an approval, a gate or a state change. Where it
writes comes only from the HR_UC_* variables the runner's uc hook set (`uc.py`): the kanban.db, HERMES_HOME and the
task id of the step; outside a step it refuses. The board is never created, and every text is masked by Hermes'
redactor. Standard library only at import: the Hermes modules come from the runner's sys.path (HR_UC_SYSPATH).
A command whose writes a sandbox denies (Codex: the run dir and the board are outside its writable roots) prints its
operation as one `RELAY` line with the step's HR_UC_RELAY nonce instead; Codex streams the command's output to the
runner, which delivers it (`uc.relay`).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

ENV = ("HR_UC_TASK", "HR_UC_HARNESS", "HR_UC_DIR", "HR_UC_KANBAN_DB", "HR_UC_HERMES_HOME", "HR_UC_SYSPATH")
OPS = {"ask": "a question for the lead or the user", "note": "a progress note",
       "send": "a message to the shared queue", "fail": "give up: the step fails with this reason"}
AUTHOR = "harness-runner:uc"
FAIL = "uc-fail"  # in the step's run dir: the reason the runner fails the step with
LIMIT = 2000  # characters of one comment
RELAY = "HR-UC-RELAY"  # `<RELAY> <nonce> <{"op", "text"} as JSON>` on stdout: an operation for the runner to deliver
PROTOCOL = "2025-06-18"


class UcError(Exception):
    pass


class Unwritable(UcError):
    """The board exists but this process cannot write it (a sandbox, a lock)."""


def context() -> dict[str, str]:
    """The step this uc belongs to; the Hermes modules importable and pointed at the step's home and board."""
    missing = [key for key in ENV if not os.environ.get(key)]
    if missing:
        raise UcError("uc: not inside a harness step (%s unset)" % ", ".join(missing))
    ctx = {key: os.environ[key] for key in ENV}
    sys.path[:0] = [p for p in ctx["HR_UC_SYSPATH"].split(os.pathsep) if p and p not in sys.path]
    os.environ["HERMES_HOME"], os.environ["HERMES_KANBAN_DB"] = ctx["HR_UC_HERMES_HOME"], ctx["HR_UC_KANBAN_DB"]
    return ctx


def _mask(text: str) -> str:
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(text, force=True)


def deliver(ctx: dict[str, str], op: str, text: str) -> str:
    """Run one operation; the confirmation line. UcError when it cannot land."""
    if op not in OPS:
        raise UcError("uc: unknown operation %r (one of %s)" % (op, ", ".join(OPS)))
    text = _mask(text.strip())
    if not text:
        raise UcError("uc %s: no text" % op)
    if op == "fail":
        path = Path(ctx["HR_UC_DIR"]) / FAIL
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(text[:LIMIT])
    body = "[uc %s from the harness %s; it grants nothing] %s" % (op, ctx["HR_UC_HARNESS"], text)
    try:
        _comment(ctx, body[:LIMIT])
    except UcError:
        if op != "fail":  # a fail is recorded for the runner even with no board to comment on
            raise
    return "uc %s: delivered to task %s" % (op, ctx["HR_UC_TASK"])


def _comment(ctx: dict[str, str], body: str) -> None:
    if not Path(ctx["HR_UC_KANBAN_DB"]).exists():
        raise UcError("uc: no kanban board at %s" % ctx["HR_UC_KANBAN_DB"])
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect_closing

    try:
        with connect_closing(db_path=Path(ctx["HR_UC_KANBAN_DB"])) as conn:
            if kanban_db.get_task(conn, ctx["HR_UC_TASK"]) is None:
                raise UcError("uc: step %s is not a task on the kanban board" % ctx["HR_UC_TASK"])
            kanban_db.add_comment(conn, ctx["HR_UC_TASK"], AUTHOR, body)
    except sqlite3.Error as exc:  # a locked board must not end `uc mcp` for the rest of the session
        raise Unwritable("uc: the kanban board is busy or unreadable (%s)" % exc) from exc


def _tools() -> list[dict]:
    field = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    return [{"name": op, "description": "%s (kanban comment on the step's task; grants nothing)" % why,
             "inputSchema": field} for op, why in OPS.items()]


def answer(ctx: dict[str, str], request: dict) -> dict | None:
    """The JSON-RPC response to one request; None for a notification."""
    method, rid, params = request.get("method"), request.get("id"), request.get("params") or {}
    if rid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "uc", "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": _tools()}
    elif method == "tools/call":
        arguments = params.get("arguments") or {}
        try:
            text, error = deliver(ctx, str(params.get("name")), str(arguments.get("text", ""))), False
        except UcError as exc:
            text, error = str(exc), True
        result = {"content": [{"type": "text", "text": text}], "isError": error}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "method not found: %s" % method}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(ctx: dict[str, str]) -> int:
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            response = answer(ctx, request) if isinstance(request, dict) else None
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


def main(argv: list[str]) -> int:
    if not argv or (argv[0] not in OPS and argv[0] != "mcp"):
        sys.stderr.write("usage: uc ask|note|send <text> | uc fail <reason> | uc mcp\n")
        return 2
    try:
        ctx = context()
        if argv[0] == "mcp":
            return serve(ctx)
        op, text = argv[0], " ".join(argv[1:])
        try:
            print(deliver(ctx, op, text))
        except (OSError, Unwritable):
            if not os.environ.get("HR_UC_RELAY"):
                raise UcError("uc %s: cannot write the step's run dir or board, and no runner relay" % op) from None
            print("%s %s %s" % (RELAY, os.environ["HR_UC_RELAY"], json.dumps({"op": op, "text": _mask(text.strip())[:LIMIT]})))
            print("uc %s: handed to the harness runner for task %s" % (op, ctx["HR_UC_TASK"]))
        return 0
    except UcError as exc:
        sys.stderr.write("%s\n" % exc)
        return 1


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))  # run as a file: its siblings must not shadow Hermes modules
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != here]
    sys.exit(main(sys.argv[1:]))
