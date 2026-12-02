"""Checks of what the user sees and controls: REQ-023, 025, 033, 034."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path

from wf_contract_fakes import FakeSubagents
from wf_contract_harness import Env, require
from wf_contract_run import deep_find, in_thread, script, strings, wait_for


def _registered(load, env: Env, monkeypatch, behave=None):
    api = FakeSubagents(env.root / "steps", behave).install(monkeypatch)
    s = load().register()
    s.user_turn("use a workflow for this")
    return api, s


def check_req_023(load, env, monkeypatch) -> None:
    req = "REQ-023"

    def behave(prompt: str, kw: dict):
        time.sleep(0.6)
        return "done", "fine"

    api, s = _registered(load, env, monkeypatch, behave)
    body = "phase('Draft')\nlog('LOG-MARK one')\n" + "\n".join(
        "await agent('card step %d', {label: 'card-%d'})" % (n, n) for n in range(1, 8))
    s.ctx.call_tool("workflow", {"script": script(body + "\nreturn 'ok'", phases=("Draft",))},
                    user_task="use a workflow for this")
    cards = s.ctx.cards
    require(req, len(cards) >= 3, "the ~4 s run posted no progress card edited while it ran (%d updates)"
            % len(cards))
    require(req, [c[0] for c in cards].count("post") == 1, "the card is not one message edited in place")
    require(req, any("card-1" in c[2] and "card-7" not in c[2] for c in cards[1:-1]),
            "no card edit showed progress while the run was going")
    gaps = [b[1] - a[1] for a, b in zip(cards[:-2], cards[1:-1])]
    require(req, all(g >= 2.9 for g in gaps), "the card was updated %.2fs apart (at most every 3 s)"
            % min(gaps or [3]))
    last = cards[-1][2]
    for needle in ("Draft", "card-1", "card-7", "LOG-MARK"):
        require(req, needle in last, "the final card does not show %s" % needle)
    require(req, "token" in last.lower(), "the card shows no tokens")


def _only_run(env: Env) -> str | None:
    runs = [p.name for p in env.runs.iterdir() if p.is_dir()] if env.runs.is_dir() else []
    return runs[0] if len(runs) == 1 else None


def _result(env: Env, run_id: str):
    path = env.runs / run_id / "result.json"
    with contextlib.suppress(OSError, ValueError):
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def check_req_025(load, env, monkeypatch) -> None:
    req = "REQ-025"
    gate = threading.Event()

    def behave(prompt: str, kw: dict):
        if "SLOW" in prompt:
            gate.wait(8)
            return "done", "LATE"
        return "done", "fine"

    api, s = _registered(load, env, monkeypatch, behave)
    require(req, "workflow" in s.ctx.commands, "no /workflow command is registered")
    body = """const r = await parallel([() => agent('fast step', {label: 'fast'}), () => agent('SLOW step', {label: 'slow'})])
return {slow_value: r[1] === null ? 'NULL' : r[1]}"""
    thread, box = in_thread(s.ctx.call_tool, "workflow", {"script": script(body)}, user_task="use a workflow")
    require(req, wait_for(lambda: api.with_prompt("SLOW step"), 15), "the run never started its agents")
    run_id = wait_for(lambda: _only_run(env), 5)
    require(req, run_id, "the running run has no run folder")
    require(req, run_id in s.command(req, "workflow", "list"), "/workflow list does not list the running run")
    s.command(req, "workflow", "skip %s slow" % run_id)
    thread.join(6)
    require(req, not thread.is_alive(), "/workflow skip did not release the skipped agent")
    result = json.loads((env.runs / run_id / "result.json").read_text(encoding="utf-8"))
    require(req, deep_find(result, "slow_value") == ["NULL"],
            "the skipped agent did not return null: %r" % deep_find(result, "slow_value"))
    require(req, run_id in s.command(req, "workflow", "show %s" % run_id), "/workflow show does not show the run")
    require(req, run_id in s.cli(req, "list"), "`hermes workflow list` does not list the run")
    require(req, run_id in s.cli(req, "show", run_id), "`hermes workflow show` does not show the run")
    gate.clear()
    shutil.rmtree(env.runs / run_id)
    thread, box = in_thread(s.ctx.call_tool, "workflow", {"script": script("return await agent('SLOW again')")},
                            user_task="use a workflow")
    require(req, wait_for(lambda: api.with_prompt("SLOW again"), 15), "the second run never started")
    run_id = wait_for(lambda: _only_run(env), 5)
    s.command(req, "workflow", "stop %s" % run_id)
    thread.join(6)
    require(req, not thread.is_alive(), "/workflow stop did not end the run")
    text = str(box.get("value", "")) + s.command(req, "workflow", "show %s" % run_id)
    require(req, "stopped" in text.lower(), "a stopped run is not reported stopped")
    gate.set()
    s.command(req, "workflow", "resume %s" % run_id)
    require(req, wait_for(lambda: len(api.with_prompt("SLOW again")) == 2, 15),
            "/workflow resume did not rerun the stopped run's unfinished agent")
    require(req, wait_for(lambda: "LATE" in strings(_result(env, run_id)), 15),
            "the resumed run did not finish with its agent's value in result.json")


@contextlib.contextmanager
def _short_home(env: Env, monkeypatch):
    """Unix socket paths are short (104 bytes on macOS): a HERMES_HOME under /tmp for these checks."""
    home = Path(tempfile.mkdtemp(prefix="wfc-", dir="/tmp"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    env.hermes_home = home
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _sockets(home: Path) -> list[Path]:
    found = []
    for folder, _, files in os.walk(home):
        found += [Path(folder) / f for f in files if stat.S_ISSOCK(os.lstat(Path(folder) / f).st_mode)]
    return found


def _ask(path: Path, request: dict, timeout: float = 20) -> str:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        try:
            client.sendall((json.dumps(request) + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = client.recv(65536)
                if not chunk:
                    break
                data += chunk
        except OSError:
            return ""
        return data.decode(errors="replace")


def _served(load, env: Env, monkeypatch, req: str):
    api, s = _registered(load, env, monkeypatch)
    s.fire("on_session_start", session_id="s1", model="m", platform="cli")
    found = wait_for(lambda: _sockets(env.hermes_home), 5)
    require(req, len(found) == 1, "after session start there is no single uc socket in HERMES_HOME: %s" % found)
    return api, s, found[0]


def check_req_033(load, env, monkeypatch) -> None:
    req = "REQ-033"
    with _short_home(env, monkeypatch):
        api, s, path = _served(load, env, monkeypatch, req)
        try:
            require(req, stat.S_IMODE(path.stat().st_mode) == 0o600,
                    "the uc socket is %o, not 0600" % stat.S_IMODE(path.stat().st_mode))
            reply = _ask(path, {"op": "run", "script": script("return await agent('uc-step')"), "args": {}})
            require(req, api.with_prompt("uc-step"), "a `uc workflow run` request did not run its agent in Hermes")
            require(req, reply.strip().startswith("{"), "the socket answered %r, not a JSON line" % reply[:200])
        finally:
            for callback in s.ctx.unload:
                callback()


def check_req_034(load, env, monkeypatch) -> None:
    req = "REQ-034"
    other = os.getuid() + 4242
    monkeypatch.setattr(os, "getuid", lambda: other)
    monkeypatch.setattr(os, "geteuid", lambda: other)
    with _short_home(env, monkeypatch):
        api, s, path = _served(load, env, monkeypatch, req)
        try:
            reply = _ask(path, {"op": "run", "script": script("return await agent('uc-foreign')"), "args": {}}, 5)
            time.sleep(1)
            require(req, not api.with_prompt("uc-foreign"), "a client of another user started a run")
            require(req, "run_id" not in reply, "the socket served a client of another user: %r" % reply[:200])
        finally:
            for callback in s.ctx.unload:
                callback()
