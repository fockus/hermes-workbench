"""Shared doubles of the script-helper tests (test_script_helpers.py, test_script_refusals.py).

The tool side is a dispatcher whose terminal and patch answers have the stock result shapes and go
through code-mode's own nested-result rule (nested._value with stock ``_detect_tool_failure``), so a
script sees what a real nested call would give it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

TERMINAL = {"type": "object", "required": ["command"], "properties": {
    "command": {"type": "string"}, "timeout": {"type": "integer"}, "workdir": {"type": "string"},
    "background": {"type": "boolean"}}}
PATCH = {"type": "object", "required": ["path", "old_string", "new_string"], "properties": {  # stock PATCH_SCHEMA
    "path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"},
    "replace_all": {"type": "boolean"}}}
ECHO = {"type": "object", "properties": {"i": {"type": "integer"}}, "required": ["i"]}

# stock terminal results (tools/terminal_tool_result.py finalize_foreground_result, _error_json)
RAN = {"ls": {"output": "a.txt\nb.txt", "exit_code": 0, "error": None},
       "false": {"output": "tail of the failure", "exit_code": 1, "error": None},
       # a foreground timeout over the cap promoted to a background spawn (terminal_tool.py:1334)
       "pytest": {"output": "Background process started", "session_id": "proc_7", "pid": 7, "exit_code": 0,
                  "error": None, "promoted_from_foreground": "started as a tracked background process"},
       # a foreground command handed to the background before it exited (terminal_tool.py:1471)
       "slow": {"output": "partial", "exit_code": None, "error": None, "status": "yielded_to_background",
                "session_id": "proc_8", "pid": 8, "notify_on_complete": True},
       # refused before it ran by a deny rule, not by a human (terminal_tool.py:1213 _error_json status=blocked)
       "denyrule": {"output": "", "exit_code": -1, "status": "blocked",
                    "error": "BLOCKED: this command matches the user-defined deny rule 'denyrule'."}}
# stock protected-instruction write guard, a human's no (tools/file_tools_write_guards.py:276)
PROTECTED_DENIED = ("BLOCKED: write to protected agent-instruction file(s) (AGENTS.md) was denied by the user. "
                    "The user has NOT consented to this write. Do NOT retry it or attempt the same edit via "
                    "another path (terminal, execute_code, etc.).")


def denied_by_user() -> str:
    from tools.approval import _COMMAND_GATE

    return _COMMAND_GATE.cli_denied.format(description="recursive delete", breaker="")


class Tools:
    """Answers SDK calls as the bridge would; ``refuse`` maps a cm_echo ``i`` to a refusal."""

    def __init__(self, refuse: dict | None = None):
        self.ran: list[tuple[str, dict]] = []
        self.refuse = refuse or {}

    def __call__(self, calls):
        from codemode import nested

        out = []
        for call in calls:
            args = call.tool.arguments(call.args, call.kwargs)
            if call.name == "tools.cm_echo" and args["i"] in self.refuse:
                out.append(self.refuse[args["i"]])
                continue
            self.ran.append((call.name, args))
            if call.name == "tools.terminal":
                raw = json.dumps(RAN.get(args["command"]) or {
                    "output": "", "exit_code": -1, "error": denied_by_user(), "status": "blocked",
                    "user_summary": "You denied the command."})
                out.append(nested._value(call.name, "terminal", raw, nested._failed("terminal", raw)))
            elif call.name == "tools.patch":
                found = args["old_string"] == "alpha"
                raw = json.dumps({"error": PROTECTED_DENIED} if args["path"].endswith("AGENTS.md") else
                                 {"success": True, "diff": "-alpha\n+ALPHA", "files_modified": [args["path"]]}
                                 if found else {"success": False, "error": "Could not find the text"})
                out.append(nested._value(call.name, "patch", raw, nested._failed("patch", raw)))
            else:
                out.append({"i": args.get("i")})
        return out

    def names(self) -> list[str]:
        return [n for n, _ in self.ran]



def fake_executor(monty):
    """An executor over the fake terminal, patch and cm_echo tools; the caller closes it."""
    from codemode import executor as ex
    from codemode import sdk

    entries = [SimpleNamespace(name=name, toolset="cm-fake", schema={"description": name, "parameters": params})
               for name, params in (("terminal", TERMINAL), ("patch", PATCH), ("cm_echo", ECHO))]
    return ex.Executor(monty.binary, lambda: sdk.build_sdk(entries, {}, {}))
