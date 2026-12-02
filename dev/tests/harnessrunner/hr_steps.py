"""Step helpers for the harness-runner tests that drive the Runner against fake CLIs."""

import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from hr_fakes import FIXTURES

from harnessrunner.api import StepSpec

NODE = shutil.which("node")


def _node_strips_types() -> bool:
    if NODE is None:
        return False
    found = re.match(r"v(\d+)\.(\d+)", subprocess.run([NODE, "--version"], capture_output=True, text=True).stdout)
    return bool(found) and (int(found[1]), int(found[2])) >= (22, 6)


needs_node = pytest.mark.skipif(not _node_strips_types(), reason="node >= 22.6 (--experimental-strip-types) "
                                                                 "is not installed")  # the Pi extensions run in node
CODEX_429 = "exceeded retry limit, last status: 429 Too Many Requests"


def make_spec(tmp_path: Path, **overrides) -> StepSpec:
    (tmp_path / "project").mkdir(exist_ok=True)
    values = {"task_id": "t-step", "role": "executor", "harness": "claude-code", "model": None, "effort": None,
              "prompt": "Reply with OK", "agent_type": None, "output_schema": None,
              "step_file": tmp_path / "step.md", "cwd": tmp_path / "project", "mb_path": tmp_path / ".memory-bank",
              "read_only": False, "network": False, "idle_timeout": None, "hard_timeout": 60, "session_id": None,
              "lane": "test", "risk": "low"}
    values.update(overrides)
    return StepSpec(**values)


class Background:
    """A blocking call (run_step / resume) in a thread; `join` re-raises what the call raised. Every one is joined
    by `join_background` before the test's isolated home is torn down (conftest, G10)."""

    running: list["Background"] = []

    def __init__(self, fn, *args):
        self.result, self.error = None, None
        self.thread = threading.Thread(target=self._call, args=(fn, args), daemon=True)
        Background.running.append(self)
        self.thread.start()

    def _call(self, fn, args) -> None:
        try:
            self.result = fn(*args)
        except BaseException as exc:  # handed to the test thread by join
            self.error = exc

    def join(self, timeout: float):
        self.thread.join(timeout)
        if self.error is not None:
            raise self.error
        return self.result


def join_background(timeout: float) -> None:
    """Wait for every Background call; AssertionError naming the calls that are still running after `timeout`."""
    deadline = time.monotonic() + timeout
    for bg in list(Background.running):
        bg.thread.join(max(0.0, deadline - time.monotonic()))
    alive = [bg for bg in Background.running if bg.thread.is_alive()]
    Background.running[:] = alive
    assert not alive, "%d background call(s) outlived the test" % len(alive)


def wait_for(predicate, timeout: float = 20):
    deadline = time.time() + timeout
    while time.time() < deadline and not predicate():
        time.sleep(0.05)
    return predicate()


def opt(argv: list[str], name: str):
    return argv[argv.index(name) + 1] if name in argv[:-1] else None


def codex_config(argv: list[str]) -> dict:
    """The `-c key=value` overrides of a Codex argv."""
    return dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv[:-1]) if a == "-c" and "=" in argv[i + 1])


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def git_tree(tmp_path: Path) -> Path:
    """`<tmp>/project` as a git repo on branch `run/feature`, with `main`, a tracked `.env` and a bare `origin`."""
    tree, remote = tmp_path / "project", tmp_path / "origin.git"
    tree.mkdir(exist_ok=True)
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(tree, "init", "-q", "-b", "main")
    git(tree, "config", "user.name", "hr")
    git(tree, "config", "user.email", "hr@example.invalid")
    (tree / "README.md").write_text("project\n")
    (tree / ".env").write_text("SECRET=1\n")
    git(tree, "add", "README.md", ".env")
    git(tree, "commit", "-q", "-m", "init")
    git(tree, "remote", "add", "origin", str(remote))
    git(tree, "push", "-q", "origin", "main")
    git(tree, "checkout", "-q", "-b", "run/feature")
    return tree


class FakeClock:
    """Injected as Runner(clock=..., sleep=...): sleeping moves time on without waiting."""

    def __init__(self, now: float):
        self.now = now
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def unknown_error_stream(tmp_path: Path) -> str:
    """Synthetic: the recorded Codex 429 stream with a message no limit pattern knows (a `stream` value)."""
    recorded = (FIXTURES / "streams" / "codex" / "rate_limit_429.jsonl").read_text()
    target = tmp_path / "unknown_error.jsonl"
    target.write_text(recorded.replace(CODEX_429, "stream disconnected before completion: internal server error"))
    return str(target.with_suffix(""))


def kanban_task(title: str = "harness step"):
    """A claimed task (claim TTL 5 s) in the kanban.db of the test's HERMES_HOME: (kanban_db, conn, id, expires)."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    conn = connect()
    task_id = kanban_db.create_task(conn, title=title)
    assert kanban_db.claim_task(conn, task_id, ttl_seconds=5) is not None
    return kanban_db, conn, task_id, claim_expires(conn, task_id)


def claim_expires(conn, task_id: str) -> int:
    return conn.execute("SELECT claim_expires FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]


def secret_stream(tmp_path: Path, harness: str, secret: str) -> str:
    """The recorded normal stream of `harness` with its reply `OK` carrying a token-like secret (a `stream` value)."""
    recorded = (FIXTURES / "streams" / harness / "normal.jsonl").read_text()
    target = tmp_path / ("%s-secret.jsonl" % harness)
    target.write_text(recorded.replace('"OK"', '"OK token=%s"' % secret))
    return str(target.with_suffix(""))
