"""Fake `claude`, `codex` and `pi` executables for the harness-runner unit tests.

`FakeBin(dir).install(name, **config)` writes an executable called `name` that runs this file's `main`; run that
way it never calls a real harness: it appends its argv, env, cwd and pid to `<dir>/<name>.log.jsonl`
and answers like the installed CLI did in the Task 2 spike — `--help` from the recorded help
fixtures, login probes from `config`, a run by replaying a recorded stream fixture. The config sits
next to the executable (`<dir>/<name>.json`) because the runner scrubs the child environment.

Run behaviour: `config["runs"][i]` applies to the i-th run (the last one repeats) and may set
`stream` (a fixture name or an absolute path without `.jsonl`), `exit`, `hang` / `silent` (seconds before
any output), `spawn_child`, `ignore_sigterm`, `stderr` (text written to stderr), `late_write` ([path, seconds]: a detached
descendant writes the file after the run ended), `no_stdin` (seconds of never reading stdin), `flood` (seconds of
progress lines without a pause), `detached_shell` (pi: hr_fake_pi.detached_shell), `sandboxed` (codex: a command
run in Codex's sandbox, hr_fake_codex.sandboxed) and `actions` — side effects in the run's cwd before any output:
`["write", path, text]` writes a file, any other list runs as a command; each is logged with its exit code.
`help_sleep` delays every `--help` answer; pi `--help` lists the flags each `--extension` registers (loaded in
`node` behind a stub) or its load error, pi `--version` prints `version`. Each record carries `exe`, the CLI path.
Claude with `--input-format stream-json` reads stdin like the real CLI: each line is logged the
moment it arrives (`{"stdin": ..., "t": ...}`), message k is answered with turn k of the fixture
(turns end at each `result`), the pinned `--session-id` / `--resume` id replaces the recorded one,
and the process exits when stdin closes; with `fold` every message after the first is folded into the
running turn (logged, never answered on its own). Pi with `--mode rpc` reads JSON commands the same way: a
`prompt` is answered with the fixture (its session id replaced by `--session-id`), a `steer` with a `STEERED`
turn, an `abort` with `agent_settled` aborted; each ends at `agent_settled` (hr_fake_pi.py). Installed as
`mb-agent-render.py` it answers like the Memory Bank renderer: Markdown with frontmatter for claude and pi, a TOML
role for codex (`render_exit` fails it).
"""

import json
import os
import queue
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import hr_fake_codex
import hr_fake_pi

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HELP_KEYS = {("exec", "resume"): "codex_exec_resume", ("exec",): "codex_exec"}


class FakeBin:
    """A directory of fake harness executables and their invocation logs."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def install(self, name: str, **config) -> Path:
        config.setdefault("fixtures", str(FIXTURES))
        (self.dir / (name + ".json")).write_text(json.dumps(config))
        target = self.dir / name
        target.write_text("#!%s -I\nimport sys\nsys.path.insert(0, %r)\nimport hr_fakes\nsys.exit(hr_fakes.main())\n"
                          % (sys.executable, str(Path(__file__).parent)))
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return target

    def log(self, name: str) -> list[dict]:
        path = self.dir / (name + ".log.jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def runs(self, name: str) -> list[dict]:
        """Harness runs only: no `--help`, login or flag probes, no stdin records."""
        return [r for r in self.log(name) if r.get("run")]

    def stdin(self, name: str) -> list[dict]:
        return [r for r in self.log(name) if "stdin" in r]

    def actions(self, name: str) -> list[dict]:
        return [r for r in self.log(name) if "action" in r]


def alive(pid: int) -> bool:
    """True while `pid` runs (a zombie counts as gone)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def _help(cfg: dict, name: str, argv: list[str]) -> str:
    key = name
    if name == "codex":
        key = HELP_KEYS.get(tuple(argv[:2])) or HELP_KEYS.get(tuple(argv[:1])) or "codex"
    if key in cfg.get("help", {}):
        return cfg["help"][key]
    return (Path(cfg["fixtures"]) / "help" / (key + ".txt")).read_text()


def _opt(argv: list[str], name: str):
    return argv[argv.index(name) + 1] if name in argv[:-1] else None


def _login(cfg: dict, name: str, argv: list[str]):
    """(stdout, stderr, rc) of a login probe, or None when argv is not one."""
    if name == "claude" and argv[:2] == ["auth", "status"]:
        status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}
        return json.dumps(cfg.get("auth", status)), cfg.get("auth_stderr", ""), cfg.get("auth_rc", 0)
    if name == "codex" and argv[:2] == ["login", "status"]:
        return "", cfg.get("auth", "Logged in using ChatGPT") + "\n", cfg.get("auth_rc", 0)
    if name == "pi" and argv in (["--version"], ["-v"]):
        return cfg.get("version", "1.5.0") + "\n", "", cfg.get("version_rc", 0)
    if name == "pi" and argv[:2] == ["auth", "check"]:
        provider = _opt(argv, "--provider")
        status = cfg.get("auth", {}).get(provider, {"status": "ready", "provider": provider})
        return json.dumps(status), "", cfg.get("auth_rc", 0)
    return None


def _log(bin_dir: str, name: str, record: dict) -> None:
    with open(os.path.join(bin_dir, name + ".log.jsonl"), "a") as fh:
        fh.write(json.dumps(record) + "\n")


def _behaviour(cfg: dict, bin_dir: str, name: str) -> dict:
    """The behaviour of this run: runs[i] over the top-level stream/exit, the last entry repeating."""
    runs = cfg.get("runs") or [{}]
    counter = Path(bin_dir) / (name + ".runs")
    index = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(index + 1))
    return {"stream": cfg.get("stream", "normal"), "exit": cfg.get("exit", 0), **runs[min(index, len(runs) - 1)]}


def _act(bin_dir: str, name: str, beh: dict) -> None:
    """What a harness could do in its cwd: edit files, run git."""
    for action in beh.get("actions", []):
        if action[0] == "write":
            Path(action[1]).write_text(action[2])
            _log(bin_dir, name, {"action": action, "rc": 0})
            continue
        proc = subprocess.run(action, capture_output=True, text=True)
        _log(bin_dir, name, {"action": action, "rc": proc.returncode, "out": (proc.stdout + proc.stderr)[-2000:]})


def _prepare(beh: dict) -> int | None:
    """Side effects before any output; returns the pid of a spawned grandchild."""
    if beh.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if beh.get("stderr"):
        sys.stderr.write(beh["stderr"] + "\n")
        sys.stderr.flush()
    if beh.get("late_write"):
        path, delay = beh["late_write"]
        subprocess.Popen(["/bin/sh", "-c", "sleep %s; echo late > '%s'" % (delay, path)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return subprocess.Popen(["/bin/sleep", "300"]).pid if beh.get("spawn_child") else None


def _wait(beh: dict) -> None:
    time.sleep(beh.get("silent", 0) + beh.get("hang", 0))
    end = time.time() + beh.get("flood", 0)
    while time.time() < end:
        sys.stdout.write(json.dumps({"type": "flood", "t": time.time()}) + "\n")
        sys.stdout.flush()


def _turns(path: Path, session: str | None) -> list[list[str]]:
    """The fixture split into turns at each `result` event, with `session` as the session id."""
    turns, current = [], []
    for line in path.read_text().splitlines():
        event = json.loads(line)
        if session and "session_id" in event:
            event["session_id"] = session
        current.append(json.dumps(event))
        if event.get("type") == "result":
            turns.append(current)
            current = []
    return turns + [current] if current else turns


def _stdin_lines(bin_dir: str, name: str) -> queue.Queue:
    """stdin lines the moment they arrive, each logged; None once stdin closes."""
    lines: queue.Queue = queue.Queue()

    def pump():
        for line in sys.stdin:
            _log(bin_dir, name, {"stdin": line.rstrip("\n"), "t": time.time()})
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    return lines


def _claude_live(bin_dir: str, beh: dict, stream: Path, argv: list[str]) -> int:
    turns = _turns(stream, _opt(argv, "--resume") or _opt(argv, "--session-id"))
    time.sleep(beh.get("no_stdin", 0))
    lines = _stdin_lines(bin_dir, "claude")
    index = 0
    while (line := lines.get()) is not None:
        if not line.strip():
            continue
        if index == 0:
            _wait(beh)
        elif beh.get("fold"):
            continue
        sys.stdout.write("\n".join(turns[min(index, len(turns) - 1)]) + "\n")
        sys.stdout.flush()
        index += 1
    return beh["exit"]


def _render(bin_dir: str, cfg: dict, argv: list[str]) -> int:
    """`mb-agent-render.py SRC --skill-dir DIR --host H`, shaped like the real renderer's output per host."""
    _log(bin_dir, "mb-agent-render.py", {"argv": argv, "t": time.time()})
    if cfg.get("render_exit"):
        sys.stderr.write("render failed\n")
        return cfg["render_exit"]
    name, host = Path(argv[0]).stem, _opt(argv, "--host") or "claude"
    body = "RENDERED-AGENT %s host=%s\nSecond line." % (name, host)
    if host == "codex":
        sys.stdout.write('name = "%s"\ndeveloper_instructions = %s\n' % (name, json.dumps(body)))
    else:
        sys.stdout.write("---\nname: %s\n---\n\n%s\n" % (name, body))
    return 0


def main() -> int:
    bin_dir, name, argv = os.path.dirname(os.path.abspath(sys.argv[0])), os.path.basename(sys.argv[0]), sys.argv[1:]
    with open(os.path.join(bin_dir, name + ".json")) as fh:
        cfg = json.load(fh)
    if name == "mb-agent-render.py":
        return _render(bin_dir, cfg, argv)
    record = {"argv": argv, "exe": sys.argv[0], "env": dict(os.environ), "cwd": os.getcwd(), "pid": os.getpid(),
              "t": time.time()}
    login = None if "--help" in argv or "-h" in argv else _login(cfg, name, argv)
    if "--help" in argv or "-h" in argv or login is not None:
        _log(bin_dir, name, record)
    if "--help" in argv or "-h" in argv:
        time.sleep(cfg.get("help_sleep", 0))
        paths = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg in ("--extension", "-e")] if name == "pi" else []
        flags, error = hr_fake_pi.extension_help(cfg.get("node", "node"), paths) if paths else ("", "")
        sys.stdout.write(_help(cfg, name, argv) + flags)
        sys.stderr.write(error)
        return 0
    if login is not None:
        sys.stdout.write(login[0])
        sys.stderr.write(login[1])
        return login[2]
    beh = _behaviour(cfg, bin_dir, name)
    _log(bin_dir, name, {**record, "run": True, "behaviour": beh, "child_pid": _prepare(beh)})
    _act(bin_dir, name, beh)
    stream = Path(cfg["fixtures"]) / "streams" / name / (beh["stream"] + ".jsonl")
    if name == "claude" and _opt(argv, "--input-format") == "stream-json":
        return _claude_live(bin_dir, beh, stream, argv)
    if name == "pi" and _opt(argv, "--mode") == "rpc":
        if beh.get("detached_shell"):
            hr_fake_pi.detached_shell(_opt(argv, "--hr-guard-rules"), beh["detached_shell"])
        hr_fake_pi.rpc(stream, _opt(argv, "--session-id") or _opt(argv, "--session"), _stdin_lines(bin_dir, "pi"),
                       lambda: _wait(beh), beh.get("refuse_steer"))
        return beh["exit"]
    lines = stream.read_text().splitlines(keepends=True)
    sys.stdout.write(lines[0])  # the session event comes first, like the real CLIs
    sys.stdout.flush()
    if name == "codex" and beh.get("sandboxed"):
        hr_fake_codex.sandboxed(argv, beh["sandboxed"])
    _wait(beh)
    sys.stdout.write("".join(lines[1:]))
    last = _opt(argv, "-o") or _opt(argv, "--output-last-message")
    if name == "codex" and last:
        messages = [e["item"]["text"] for e in map(json.loads, stream.read_text().splitlines())
                    if e.get("type") == "item.completed" and e["item"].get("type") == "agent_message"]
        Path(last).write_text(messages[-1] if messages else "")
    return beh["exit"]


if __name__ == "__main__":
    sys.exit(main())
