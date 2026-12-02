"""Running a workflow and reading what it left: the run folder, its result and the runner processes."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from wf_contract_harness import Env, violated

ENGINE_TIMEOUT = 60.0


def go(req: str, engine: Any, source: str, args: Any = None, budget: int | None = None,
       entry: str = "user", approved: bool = True, timeout: float = ENGINE_TIMEOUT) -> Any:
    """``engine.run`` bounded in time; a run that never ends is a violation, not a hang."""
    box: dict = {}

    def target() -> None:
        try:
            box["summary"] = engine.run(source, args=args, budget_tokens=budget, entry=entry,
                                        approved=approved)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller's thread
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        reap_runners()
        violated(req, "the run did not end within %ds" % timeout)
    if "error" in box:
        raise box["error"]
    return box["summary"]


def in_thread(fn: Callable, *args: Any, **kw: Any) -> tuple[threading.Thread, dict]:
    box: dict = {}

    def target() -> None:
        try:
            box["value"] = fn(*args, **kw)
        except BaseException as exc:  # noqa: BLE001 - read by the caller
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


def runner_pids() -> list[int]:
    """Live ``runner/main.mjs`` processes started by this process (directly or one level down)."""
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,command="], capture_output=True, text=True).stdout
    rows = [line.split(None, 2) for line in out.splitlines() if len(line.split(None, 2)) == 3]
    kids = {int(p) for p, pp, _ in rows if int(pp) == os.getpid()}
    return [int(p) for p, pp, cmd in rows
            if "main.mjs" in cmd and (int(pp) == os.getpid() or int(pp) in kids)]


def reap_runners(timeout: float = 5.0) -> None:
    """Kill the runners until none shows on two polls 0.3 s apart: an engine may start a new one."""
    deadline, clear = time.perf_counter() + timeout, 0
    while clear < 2 and time.perf_counter() < deadline:
        pids = runner_pids()
        clear = 0 if pids else clear + 1
        for pid in pids:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.3)


def reap_until_done(thread: threading.Thread, timeout: float = 15.0) -> None:
    """Reap the runners until the engine ``thread`` ends, so it cannot leave an orphan behind."""
    deadline = time.perf_counter() + timeout
    while thread.is_alive() and time.perf_counter() < deadline:
        reap_runners(timeout=1.0)
        thread.join(0.2)
    reap_runners()


# ── reading a run ───────────────────────────────────────────────────────────


def run_dir(env: Env, summary: Any) -> Path:
    return env.runs / str(summary.run_id)


def run_text(env: Env, summary: Any) -> str:
    """The summary text plus every file of the run folder except the script."""
    parts = [str(getattr(summary, "text", ""))]
    folder = run_dir(env, summary)
    if folder.is_dir():
        for path in sorted(folder.rglob("*")):
            if path.is_file() and not path.name.startswith("script"):
                parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def result_json(env: Env, summary: Any) -> Any:
    path = run_dir(env, summary) / "result.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def deep_find(obj: Any, key: str) -> list:
    """Every value stored under ``key`` anywhere in a JSON value."""
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                found.append(v)
            found += deep_find(v, key)
    elif isinstance(obj, list):
        for v in obj:
            found += deep_find(v, key)
    return found


def strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in strings(v)]
    if isinstance(obj, list):
        return [s for v in obj for s in strings(v)]
    return []


def wait_for(predicate: Callable[[], Any], timeout: float = 10.0) -> Any:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    return predicate()


def script(body: str, name: str = "t", phases: tuple = ()) -> str:
    """A workflow script: a pure-literal meta block, then the body."""
    meta = {"name": name, "description": "%s workflow" % name}
    if phases:
        meta["phases"] = [{"title": t} for t in phases]
    return "export const meta = %s\n%s\n" % (json.dumps(meta), body.strip())
