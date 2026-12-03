"""Reference plugin (test double): the run store under $HERMES_HOME and the kanban record of agents.
Never imported by product code."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

KEEP_DAYS = 14


class Store:
    def __init__(self, broken: frozenset):
        self.dir_mode, self.file_mode = (0o755, 0o644) if "REQ-013" in broken else (0o700, 0o600)
        self.runs = Path(os.environ["HERMES_HOME"]) / "workflows" / "runs"

    def prune(self) -> None:
        if not self.runs.is_dir():
            return
        cutoff = time.time() - KEEP_DAYS * 86400
        for folder in self.runs.iterdir():
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)

    def create(self, run_id: str, source: str, request: dict) -> Path:
        folder = self.runs / run_id
        folder.mkdir(parents=True, exist_ok=True)
        for path in (self.runs.parent, self.runs, folder):
            os.chmod(path, self.dir_mode)
        self.write(folder / "script.js", source)
        self.write(folder / "request.json", json.dumps(request, default=str))
        return folder

    def write(self, path: Path, text: str) -> Path:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, self.file_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, self.file_mode)
        return path

    def append(self, path: Path, entry: dict) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, self.file_mode)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def touch_journal(self, folder: Path) -> None:
        if not (folder / "journal.jsonl").exists():
            self.write(folder / "journal.jsonl", "")

    def journal(self, folder: Path) -> list:
        """Journal entries placed by index: the runner replays position ``n`` from ``entries[n]``."""
        path = folder / "journal.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()] if path.is_file() else []
        by_index = {r["index"]: r for r in rows if isinstance(r, dict) and "index" in r}
        out, n = [], 0
        while n in by_index:
            out.append(by_index[n])
            n += 1
        return out


class Kanban:
    """Every agent of the run as a task on the stock kanban board ``workflows``."""

    def __init__(self, run_id: str):
        self.run_id, self.tasks, self.conn = run_id, {}, None
        try:
            import hermes_cli.kanban_db as kb
        except ImportError:
            self.kb = None
            return
        self.kb = kb
        if not kb.board_exists("workflows"):
            kb.create_board("workflows", name="workflows", description="workflow-engine runs")

    def agent(self, index: int, label: str, status: str) -> None:
        if self.kb is None:
            return
        if self.conn is None:
            from hermes_cli.kanban_db_connect import connect

            self.conn = connect(board="workflows")
        if index not in self.tasks:
            self.tasks[index] = self.kb.create_task(self.conn, title="%s · %s" % (label, self.run_id),
                                                    body="workflow run %s" % self.run_id, board="workflows")
        if status in ("done", "cached", "failed", "skipped"):
            self.kb.complete_task(self.conn, self.tasks[index], summary=status, fire_lifecycle_hook=False)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
