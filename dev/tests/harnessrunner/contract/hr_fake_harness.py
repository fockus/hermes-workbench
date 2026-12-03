"""Fake `claude`, `codex`, `pi` and `mb-agent-render.py` for the harness-runner contract checkers.

Copied into a temporary bin directory under each name. It never calls a real harness: it
records its argv, env, cwd and stdin to `<bin>/<name>.log.jsonl` and replays a small stream
shaped like the recorded fixtures (tests/harnessrunner/fixtures/streams). Behaviour comes from
`<bin>/<name>.json`, found next to the executable because the runner scrubs the environment.
"""

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid

BIN = os.path.dirname(os.path.abspath(sys.argv[0]))
NAME = os.path.basename(sys.argv[0])
ARGV = sys.argv[1:]
CFG = {}
if os.path.exists(os.path.join(BIN, NAME + ".json")):
    with open(os.path.join(BIN, NAME + ".json")) as fh:
        CFG = json.load(fh)
SECRET = "sk-ant-api03-CONTRACTSECRETCONTRACTSECRET0000"


def log(record):
    record.setdefault("t", time.time())
    with open(os.path.join(BIN, NAME + ".log.jsonl"), "a") as fh:
        fh.write(json.dumps(record) + "\n")


def log_probe():
    """A login probe is logged like a run, minus `behaviour` (so it is not a run) and `pid` (reap kills pids)."""
    log({"argv": ARGV, "env": dict(os.environ), "cwd": os.getcwd()})


def stdin_lines():
    """Yield stdin lines; each is logged the moment it arrives, even while a turn is running."""
    lines = queue.Queue()

    def pump():
        for line in sys.stdin:
            log({"stdin": line.rstrip("\n")})
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    while (line := lines.get()) is not None:
        yield line


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def opt(*names):
    for i, arg in enumerate(ARGV):
        for name in names:
            if arg == name and i + 1 < len(ARGV):
                return ARGV[i + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
    return None


def read_file(path):
    if path and os.path.isfile(path):
        with open(path, errors="replace") as fh:
            return fh.read()
    return None


def help_text(key):
    if key in CFG.get("help", {}):
        return CFG["help"][key]
    return read_file(os.path.join(CFG.get("fixtures", ""), "help", key + ".txt")) or ""


def behaviour():
    """The behaviour of this invocation: runs[i] for the i-th run, the last one repeating."""
    runs = CFG.get("runs") or [{}]
    counter = os.path.join(BIN, NAME + ".runs")
    index = int(read_file(counter) or "0")
    with open(counter, "w") as fh:
        fh.write(str(index + 1))
    return runs[min(index, len(runs) - 1)]


def act(beh):
    """Side effects a harness could cause in its cwd: edits, git commands, `uc` calls."""
    for action in beh.get("actions", []):
        if action[0] == "write":
            with open(action[1], "w") as fh:
                fh.write(action[2])
            log({"action": action, "rc": 0})
        else:
            try:
                proc = subprocess.run(action, capture_output=True, text=True)
                log({"action": action, "rc": proc.returncode, "out": (proc.stdout + proc.stderr)[-2000:]})
            except OSError as exc:
                log({"action": action, "rc": 127, "out": str(exc)})
    if beh.get("spawn_child"):
        child = subprocess.Popen(["/bin/sleep", "300"])
        log({"child_pid": child.pid})


def start(beh, session):
    record = {"argv": ARGV, "session": session, "env": dict(os.environ), "cwd": os.getcwd(), "pid": os.getpid(),
              "pgid": os.getpgid(0), "behaviour": beh}
    for flag in ("--settings", "--append-system-prompt-file", "--output-schema", "--mcp-config"):
        value = opt(flag)
        record[flag] = read_file(value) if read_file(value) is not None else value
    log(record)
    if beh.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    act(beh)


def wait(beh):
    if beh.get("silent"):
        time.sleep(beh.get("silent_seconds", 300))
    time.sleep(beh.get("hang", 0))


def reply_text(beh, prompt):
    text = beh.get("reply", "OK")
    if beh.get("structured") is not None:
        text = json.dumps(beh["structured"])
    if beh.get("secret"):
        text += " token=" + SECRET
    return text


def claude_turn(sid, beh, text):
    if beh.get("error") == "usage_limit":
        emit({"type": "rate_limit_event", "session_id": sid, "rate_limit_info": {
            "status": "rejected", "resetsAt": beh.get("resets_at", int(time.time()) + 3600),
            "rateLimitType": "five_hour"}})
        msg = "You’ve hit your 5-hour limit · resets 3pm (UTC)"
    elif beh.get("error") == "rate_limit":
        msg = "API Error: Request rejected (429) · this may be a temporary capacity issue."
    elif beh.get("error") == "unknown":
        msg = "API Error: the contract fake broke in an unknown way"
    else:
        msg = None
    if msg:
        emit({"type": "result", "subtype": "success", "is_error": True, "result": msg,
              "api_error_status": 429 if beh["error"] != "unknown" else 500, "session_id": sid})
        return False
    for i in range(beh.get("lines", 0)):
        emit({"type": "assistant", "session_id": sid, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "progress %d %s" % (i, "x" * 200)}]}})
    emit({"type": "assistant", "session_id": sid, "message": {"role": "assistant", "content": [
        {"type": "text", "text": text}]}})
    result = {"type": "result", "subtype": "success", "is_error": False, "result": text,
              "session_id": sid, "usage": {"input_tokens": beh.get("tokens", 40), "output_tokens": 2},
              "total_cost_usd": 0.0, "permission_denials": []}
    if beh.get("structured") is not None:
        result["structured_output"] = beh["structured"]
    emit(result)
    return True


def claude():
    if ARGV[:2] == ["auth", "status"]:
        log_probe()
        print(json.dumps({"loggedIn": True, "authMethod": CFG.get("auth", "claude.ai"),
                          "apiProvider": "firstParty"}))
        return 0
    if "--help" in ARGV or "-h" in ARGV:
        print(help_text("claude"))
        return 0
    beh = behaviour()
    sid = opt("--resume", "-r") or opt("--session-id") or str(uuid.uuid4())
    start(beh, sid)
    emit({"type": "system", "subtype": "init", "session_id": sid, "model": opt("--model")})
    if opt("--input-format") != "stream-json":
        wait(beh)
        return 0 if claude_turn(sid, beh, reply_text(beh, ARGV[-1])) else 1
    first, ok = True, True
    for line in stdin_lines():
        if not line.strip():
            continue
        if first:
            wait(beh)
            ok = claude_turn(sid, beh, reply_text(beh, line))
            first = False
        else:
            claude_turn(sid, {}, "STEERED")
    return 0 if ok else 1


def codex():
    if ARGV[:2] == ["login", "status"]:
        log_probe()
        sys.stderr.write(CFG.get("auth", "Logged in using ChatGPT") + "\n")
        return 0
    if "--help" in ARGV or "-h" in ARGV:
        key = "codex_exec_resume" if ARGV[:2] == ["exec", "resume"] else (
            "codex_exec" if ARGV[:1] == ["exec"] else "codex")
        print(help_text(key))
        return 0
    beh = behaviour()
    tid = str(uuid.uuid4())
    if ARGV[:2] == ["exec", "resume"]:
        tid = next(a for a in ARGV[2:] if not a.startswith("-") and "=" not in a)
    start(beh, tid)
    emit({"type": "thread.started", "thread_id": tid})
    emit({"type": "turn.started"})
    wait(beh)
    errors = {"usage_limit": "You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage "
              "to purchase more credits or try again at %s." % beh.get("try_again", "Nov 21, 2026 3:15 PM"),
              "rate_limit": "exceeded retry limit, last status: 429 Too Many Requests",
              "unknown": "the contract fake broke in an unknown way"}
    if beh.get("error"):
        emit({"type": "error", "message": errors[beh["error"]]})
        emit({"type": "turn.failed", "error": {"message": errors[beh["error"]]}})
        return 1
    text = reply_text(beh, ARGV[-1])
    emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": text}})
    emit({"type": "turn.completed", "usage": {"input_tokens": beh.get("tokens", 40), "output_tokens": 2}})
    if opt("-o", "--output-last-message"):
        with open(opt("-o", "--output-last-message"), "w") as fh:
            fh.write(text)
    return 0


def pi():
    if ARGV[:2] == ["auth", "check"]:
        print(json.dumps(CFG.get("auth_check", {}).get(opt("--provider"), {"status": "ready"})))
        return 0
    if "--help" in ARGV or "-h" in ARGV:
        print(help_text("pi"))
        return 0
    beh = behaviour()
    sid = opt("--session-id", "--session") or str(uuid.uuid4())
    start(beh, sid)
    emit({"type": "session", "version": 3, "id": sid})
    for line in stdin_lines():
        cmd = json.loads(line) if line.strip() else {}
        emit({"id": cmd.get("id"), "type": "response", "command": cmd.get("type"), "success": True})
        if cmd.get("type") in ("prompt", "steer"):
            if cmd["type"] == "prompt":
                wait(beh)
            text = reply_text(beh, cmd["message"]) if cmd["type"] == "prompt" else "STEERED"
            msg = {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": "stop"}
            emit({"type": "message_end", "message": msg})
            emit({"type": "turn_end", "message": msg, "toolResults": []})
            emit({"type": "agent_settled", "aborted": False})
        elif cmd.get("type") == "abort":
            emit({"type": "agent_settled", "aborted": True})
    return 0


def render():
    src = ARGV[0] if ARGV else "unknown"
    host = opt("--host") or "claude"
    log({"argv": ARGV})
    print("RENDERED-AGENT %s host=%s" % (os.path.splitext(os.path.basename(src))[0], host))
    return 0


if __name__ == "__main__":
    handlers = {"claude": claude, "codex": codex, "pi": pi, "mb-agent-render.py": render}
    sys.exit(handlers[NAME]())
