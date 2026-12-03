"""Shared plumbing of the harness-runner contract checkers.

Every contract breach is reported through `report`/`violation`, which print one
`CONTRACT VIOLATION REQ-NNN: ...` line per breach at column 0. The gate's `output_ere`
anchors on that line, so a checker that breaks for any other reason (a typo, an error in
this module, a traceback that merely quotes the text) never counts as the declared red.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parent / "fixtures"
FAKE_SOURCE = HERE / "hr_fake_harness.py"
SCRUBBED_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")
SECRET_SAMPLE = "sk-ant-api03-CONTRACTSECRETCONTRACTSECRET0000"  # what hr_fake_harness emits with secret=True


def violation(req: str, message: str) -> str:
    return "CONTRACT VIOLATION %s: %s" % (req, message)


def report(violations: list[str]) -> None:
    """Fail the checker with every breach on its own marker line; pass when there are none."""
    if violations:
        pytest.fail("\n".join(violations), pytrace=False)


def require(module: str, req: str):
    """Import a product module; its absence is a breach of `req`, any other ImportError is not."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        missing = getattr(exc, "name", None) or ""
        if missing == "harnessrunner" or missing.startswith("harnessrunner."):
            report([violation(req, "%s is not importable (%s)" % (module, exc))])
        raise


class Sandbox:
    """Temporary HOME/HERMES_HOME, fake harness binaries first on a minimal PATH, a fake skill root."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.root = tmp_path
        self.home = tmp_path / "home"
        self.hermes_home = self.home / ".hermes"
        self.bin = tmp_path / "fakebin"
        self.skills = tmp_path / "skills" / "memory-bank"
        self.mb_path = tmp_path / "project" / ".memory-bank"
        self.cwd = tmp_path / "project"
        for path in (self.hermes_home, self.bin, self.mb_path, self.skills / "scripts", self.skills / "agents"):
            path.mkdir(parents=True, exist_ok=True)
        (self.skills / "agents" / "mb-reviewer.md").write_text("---\nname: mb-reviewer\n---\nReview.\n")
        for name in ("claude", "codex", "pi"):
            self.install(name)
        self.install("mb-agent-render.py", self.skills / "scripts")
        for host in ("claude", "codex"):
            self.link_skill(host, self.skills)
        self.mp = monkeypatch
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("HERMES_HOME", str(self.hermes_home))
        monkeypatch.setenv("MB_SKILLS_ROOT", str(self.skills))
        monkeypatch.setenv("PATH", "%s:/usr/bin:/bin" % self.bin)
        monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
        for key in SCRUBBED_KEYS:
            monkeypatch.setenv(key, "sk-contract-dummy-" + key.lower())
        monkeypatch.setenv("HR_CONTRACT_NOT_ALLOWLISTED", "leak")
        self.configure("claude")
        self.configure("codex")
        self.configure("pi")

    def install(self, name: str, directory: Path | None = None) -> Path:
        target = (directory or self.bin) / name
        target.write_text("#!%s -I\n%s" % (sys.executable, FAKE_SOURCE.read_text()))
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return target

    def link_skill(self, host: str, source: Path) -> None:
        skills_dir = {"claude": ".claude/skills", "codex": ".codex/skills", "pi": ".pi/agent/skills"}[host]
        link = self.home / skills_dir / "memory-bank"
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(source)

    def unlink_skill(self, host: str) -> None:
        skills_dir = {"claude": ".claude/skills", "codex": ".codex/skills", "pi": ".pi/agent/skills"}[host]
        link = self.home / skills_dir / "memory-bank"
        if link.is_symlink() or link.exists():
            link.unlink()

    def configure(self, name: str, **config) -> None:
        config.setdefault("fixtures", str(FIXTURES))
        (self.bin / (name + ".json")).write_text(json.dumps(config))

    def profile(self, harness: str, text: str, project: bool = False) -> Path:
        """User layer `$HERMES_HOME/harness/<h>.yaml`, or project layer `<cwd>/.hermes/harness/<h>.yaml`."""
        base = self.cwd / ".hermes" / "harness" if project else self.hermes_home / "harness"
        base.mkdir(parents=True, exist_ok=True)
        (base / (harness + ".yaml")).write_text(text)
        return base / (harness + ".yaml")

    def calls(self, name: str) -> list[dict]:
        """Run invocations of a fake (not --help / auth probes), in order."""
        return [r for r in self.log(name) if "argv" in r and "behaviour" in r]

    def log(self, name: str) -> list[dict]:
        path = self.bin / (name + ".log.jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def git_tree(self) -> Path:
        """`cwd` as a git repo on branch `run/feature` with `main` and a bare `origin`."""
        remote = self.root / "origin.git"
        git(self.root, "init", "-q", "--bare", str(remote))
        git(self.cwd, "init", "-q", "-b", "main")
        git(self.cwd, "config", "user.name", "contract")
        git(self.cwd, "config", "user.email", "contract@example.invalid")
        (self.cwd / "README.md").write_text("contract\n")
        (self.cwd / ".env").write_text("SECRET=1\n")
        git(self.cwd, "add", "README.md", ".env")
        git(self.cwd, "commit", "-q", "-m", "init")
        git(self.cwd, "remote", "add", "origin", str(remote))
        git(self.cwd, "push", "-q", "origin", "main")
        git(self.cwd, "checkout", "-q", "-b", "run/feature")
        return self.cwd


def git(cwd: Path, *args: str) -> str:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_AUTHOR_NAME": "c", "GIT_AUTHOR_EMAIL": "c@example.invalid",
           "GIT_COMMITTER_NAME": "c", "GIT_COMMITTER_EMAIL": "c@example.invalid"}
    proc = subprocess.run([shutil.which("git", path=env["PATH"]) or "git", *args], cwd=cwd, env=env,
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


REAP_JOIN = 30.0  # seconds reap waits for the background steps once their harnesses are killed


class Background:
    """Run a blocking call (run_step / resume) in a thread and collect its result or error. Every one is joined
    by `reap`, before the sandbox's HOME and HERMES_HOME are restored (G10)."""

    running: list["Background"] = []

    def __init__(self, fn, *args):
        self.result = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(fn, *args), daemon=True)
        Background.running.append(self)
        self.thread.start()

    def _run(self, fn, *args):
        try:
            self.result = fn(*args)
        except BaseException as exc:  # handed to the checker, which decides
            self.error = exc

    def join(self, timeout: float):
        self.thread.join(timeout)
        return self.result


def reap(sb: Sandbox) -> None:
    """Kill every process a fake recorded, so a failing checker leaves no orphan behind; then wait for every
    background step, so none writes its records after the sandbox's home is gone (into the real ~/.hermes)."""
    for name in ("claude", "codex", "pi"):
        for record in sb.log(name):
            for key in ("pid", "child_pid"):
                if record.get(key):
                    try:
                        os.kill(record[key], 9)
                    except OSError:
                        pass
    deadline = time.monotonic() + REAP_JOIN
    while Background.running:
        Background.running.pop().thread.join(max(0.0, deadline - time.monotonic()))


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout
    except OSError:
        return True
    return bool(state.strip()) and not state.strip().startswith("Z")
