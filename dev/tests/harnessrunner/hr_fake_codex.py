"""Codex parts of the fake harness CLIs (hr_fakes): a shell command run the way Codex's sandbox runs it on macOS.

`sandboxed` runs the command under `sandbox-exec` (Seatbelt, which Codex uses) with the step's `-s` / `-c
sandbox_mode=` mode: `read-only` may write nowhere, `workspace-write` only in the step cwd (Codex also allows
TMPDIR; the tests' HERMES_HOME lives in a temporary dir, so it is left out here). It prints the command as Codex's
`item.completed` `command_execution` event, with the command's stdout and stderr as `aggregated_output`.
"""

import json
import os
import subprocess
import sys


def _mode(argv: list[str]) -> str:
    if "-s" in argv[:-1]:
        return argv[argv.index("-s") + 1]
    return next((a.split("=", 1)[1] for a in argv if a.startswith("sandbox_mode=")), "workspace-write")


def policy(argv: list[str], cwd: str) -> str:
    allow = ['(subpath "/dev")']
    if _mode(argv) == "workspace-write":
        allow.append('(subpath %s)' % json.dumps(os.path.realpath(cwd)))
    return "(version 1)(allow default)(deny file-write*)(allow file-write* %s)" % " ".join(allow)


def sandboxed(argv: list[str], command: list[str]) -> None:
    cwd = argv[argv.index("-C") + 1] if "-C" in argv[:-1] else os.getcwd()
    proc = subprocess.run(["/usr/bin/sandbox-exec", "-p", policy(argv, cwd), *command], cwd=cwd,
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    item = {"id": "item_0", "type": "command_execution", "command": " ".join(command),
            "aggregated_output": proc.stdout + proc.stderr, "exit_code": proc.returncode,
            "status": "completed" if proc.returncode == 0 else "failed"}
    sys.stdout.write(json.dumps({"type": "item.completed", "item": item}) + "\n")
    sys.stdout.flush()
