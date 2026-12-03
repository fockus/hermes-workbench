"""Pi parts of the fake harness CLIs (hr_fakes): `pi --mode rpc` and the extension flags `pi --help` lists."""

import json
import queue
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

LOADER = ("const flags = []; for (const p of process.argv.slice(1)) { const m = await import(p); m.default({on() {}, "
          "registerFlag: (n) => flags.push(n), getFlag() {}, registerMcpServer() {}}); } console.log(flags.join(' '));")


def extension_help(node: str, paths: list[str]) -> tuple[str, str]:
    """(stdout, stderr) Pi adds to `--help` for `--extension` paths: each loaded in node behind a stub `pi`, the
    flags they register listed like Pi's "Extension CLI Flags", or Pi's load error."""
    try:
        proc = subprocess.run([node, "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e",
                               LOADER, *paths], capture_output=True, text=True, timeout=30)
    except OSError as exc:
        proc = subprocess.CompletedProcess([], 1, "", str(exc))
    if proc.returncode:
        error = next((line for line in proc.stderr.splitlines() if "Error" in line), proc.stderr.strip()[-300:])
        return "", 'Error: Failed to load extension "%s": %s\n' % (paths[0], error)
    return "\nExtension CLI Flags:\n" + "".join("  --%s <value>\n" % flag for flag in proc.stdout.split()), ""


def detached_shell(rules: str, pid_file: str) -> None:
    """What Pi's bash tool does with a guarded `cmd &`: a shell in its own session (Pi spawns it detached) runs the
    guard's prefix, which records its group in the rules' `groups` file, leaves a sleep behind and exits."""
    groups = json.loads(Path(rules).read_text())["groups"]
    subprocess.run(["/bin/sh", "-c", 'printf "%%s\\n" $$ >> %s; /bin/sleep 300 & echo $! > %s'
                    % (shlex.quote(groups), shlex.quote(pid_file))], start_new_session=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


def _out(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def rpc(stream: Path, session: str | None, lines: queue.Queue, wait: Callable[[], None],
        refuse_steer: str | None = None) -> None:
    """`pi --mode rpc`: one JSON command per stdin line, answered like docs/rpc.md says; returns when stdin closes.
    With `refuse_steer` a steer gets `success: false` with that error and changes nothing."""
    events = [json.loads(line) for line in stream.read_text().splitlines()]
    if session:
        events[0]["id"] = session
    _out(events[0])
    while (line := lines.get()) is not None:
        cmd = json.loads(line) if line.strip() else {}
        if cmd.get("type") == "steer" and refuse_steer:
            _out({"id": cmd.get("id"), "type": "response", "command": "steer", "success": False, "error": refuse_steer})
            continue
        _out({"id": cmd.get("id"), "type": "response", "command": cmd.get("type"), "success": True})
        if cmd.get("type") == "prompt":
            wait()
            for event in events[2:]:
                _out(event)
        elif cmd.get("type") == "steer":
            msg = {"role": "assistant", "content": [{"type": "text", "text": "STEERED"}], "stopReason": "stop"}
            _out({"type": "message_end", "message": msg})
            _out({"type": "agent_settled", "aborted": False})
        elif cmd.get("type") == "abort":
            _out({"type": "agent_settled", "aborted": True})
