"""Resolve board transcript tails inside the Hermes profile.

An unscoped peek prefers a transcript hint under ``transcripts`` or ``cache/delegation/live``;
then a live delegation log for subagents or user/assistant rows from ``state.db`` for sessions.
Step hints in the live directory are used only for a status projection. A session-scoped peek
checks the exact native session ID and reads only its DB rows: board hints cannot prove ownership.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Optional

from . import scrub

MAX_LINES = 80
MAX_LINE = 400
MAX_PATH = 512
MAX_TAIL_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_DB_TEXT_BYTES = 16 * 1024
MIN_GOAL_MATCH = 12  # a shorter task is too generic to identify a delegation by its goal
_TRANSCRIPTS = ("transcripts",)
_LIVE = ("cache", "delegation", "live")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_DB = "state.db"


def _one_line(text: Any) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def _source_parts(home: Path, raw: Any, *roots: tuple[str, ...]) -> Optional[tuple[str, ...]]:
    if not isinstance(raw, str) or not raw or "\0" in raw:
        return None
    try:
        parts = Path(raw).relative_to(home).parts
    except ValueError:
        return None
    if ".." not in parts and any(parts[:len(root)] == root and len(parts) > len(root) for root in roots):
        return parts
    return None


@contextmanager
def _directory(anchor: Path | int, parts: tuple[str, ...]) -> Iterator[int]:
    fd = os.dup(anchor) if isinstance(anchor, int) else os.open(anchor, _DIR_FLAGS)
    try:
        for part in parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular_file(anchor: Path | int, parts: tuple[str, ...]) -> Iterator[tuple[BinaryIO, int]]:
    with _directory(anchor, parts[:-1]) as parent:
        fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("not a regular file")
            with open(fd, "rb", buffering=0, closefd=False) as stream:
                yield stream, info.st_size
        finally:
            os.close(fd)


def _tail_file(home: Path, parts: tuple[str, ...], lines: int) -> List[str]:
    try:
        with _regular_file(home, parts) as (stream, size):
            start = max(size - MAX_TAIL_BYTES, 0)
            stream.seek(start)
            data = stream.read(size - start)
    except (OSError, ValueError):
        return []
    if start:
        data = data.partition(b"\n")[2]  # discard a partial line, including a cut token
    rows = [scrub.clean(row, MAX_LINE) for row in data.decode("utf-8", "replace").splitlines()]
    return [row for row in rows if row][-lines:]


def _manifest(anchor: Path | int, parts: tuple[str, ...]) -> Dict[str, Any]:
    try:
        with _regular_file(anchor, parts) as (stream, size):
            if size > MAX_MANIFEST_BYTES:
                return {}
            data = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            return {}
        obj = json.loads(data.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _db_text(value: bytes) -> str:
    text = value[:MAX_DB_TEXT_BYTES].decode("utf-8", "replace")
    if len(value) > MAX_DB_TEXT_BYTES and text and not text[-1].isspace():
        # Do not expose a credential fragment that ended at the byte boundary.
        fields = text.rsplit(maxsplit=1)
        return fields[0] if len(fields) == 2 else ""
    return text


def open_state_db(home: Path) -> Optional[sqlite3.Connection]:
    """Open the fixed profile database read-only, preserving WAL; the caller closes it."""
    home = Path(os.path.abspath(home))
    # ponytail: stdlib SQLite reopens by path to use WAL/SHM normally. These checks are not
    # race-proof; the profile root and its writers must be trusted. A custom VFS could pin files.
    try:
        with _directory(home, ()) as root:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    with _regular_file(root, (_DB + suffix,)):
                        continue
                except FileNotFoundError:
                    if not suffix:
                        return None
            return sqlite3.connect((home / _DB).as_uri() + "?mode=ro", uri=True, timeout=1.0)
    except (OSError, ValueError, sqlite3.Error):
        return None


class Peeker:
    """Tail resolution over one board and the Hermes home that owns it."""

    def __init__(self, board: Any, home: Path):
        self.board = board
        self.home = Path(os.path.abspath(home))

    def _entry(self, ident: str) -> Optional[Dict[str, Any]]:
        try:
            agents = self.board.read().get("agents")
        except Exception:  # noqa: BLE001 - a corrupt board resolves nothing, honestly
            return None
        if not isinstance(agents, dict):
            return None
        entry = agents.get(ident)
        if isinstance(entry, dict):
            return entry
        for candidate in agents.values():
            if isinstance(candidate, dict) and str(candidate.get("session_id") or "") == ident:
                return candidate
        return None

    def tail(self, agent_id: Any, lines: int = MAX_LINES, *,
             caller_session_id: Optional[str] = None) -> Dict[str, Any]:
        """Return a tail or an error; None leaves lookup unscoped for the CLI."""
        ident = str(agent_id or "").strip()
        if not ident:
            return {"error": "peek_unresolved", "reason": "agent_id is empty"}
        entry = self._entry(ident)
        label = scrub.clean(ident, MAX_LINE)
        if entry is None or (caller_session_id is not None and (
                not caller_session_id or entry.get("session_id") != caller_session_id)):
            return {"error": "peek_unresolved",
                    "reason": "agent %r is not on the board and has no resolvable transcript" % label}
        lines = min(max(lines, 1), MAX_LINES)
        if caller_session_id is not None:
            rows = self._session_tail(caller_session_id, lines)
            if rows:
                return self._result("session_db", (_DB,), rows)
            return {"error": "peek_unresolved", "reason": "no session transcript matched %r" % label}

        path = _source_parts(self.home, entry.get("transcript_path"), _TRANSCRIPTS, _LIVE)
        if path:
            rows = _tail_file(self.home, path, lines)
            if rows:
                return self._result("transcript_path", path, rows, self._step(entry))
        kind = entry.get("kind")
        if kind == "subagent":
            found = self._live_log(entry, lines)
            if found is not None:
                return found
        if kind == "session":
            rows = self._session_tail(entry.get("session_id") or entry.get("agent_id"), lines)
            if rows:
                return self._result("session_db", (_DB,), rows, self._step(entry))
        return {"error": "peek_unresolved",
                "reason": "no transcript_path, live delegation log or session transcript matched %r"
                          % label}

    def _result(self, kind: str, parts: tuple[str, ...], rows: List[str],
                step: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        path = scrub.clean(str(self.home.joinpath(*parts)), MAX_PATH)
        return {"source": {"kind": kind, "path": path, "shown": len(rows)},
                "lines": rows, "step": step}

    def _live_log(self, entry: Dict[str, Any], lines: int) -> Optional[Dict[str, Any]]:
        """Newest log whose full goal starts with the board's clipped task; report ties."""
        task = _one_line(entry.get("task"))
        if len(task) < MIN_GOAL_MATCH:
            return None
        newest = ""
        candidates: set[tuple[str, ...]] = set()
        try:
            with _directory(self.home, _LIVE) as root, os.scandir(root) as delegations:
                for delegation in delegations:
                    data = _manifest(root, (delegation.name, "manifest.json"))
                    started = data.get("started")
                    started = started if isinstance(started, str) else ""
                    tasks = data.get("tasks")
                    if started < newest or not isinstance(tasks, list):
                        continue
                    for item in tasks:
                        if not isinstance(item, dict) or not _one_line(item.get("goal")).startswith(task):
                            continue
                        raw = item.get("log")
                        index = item.get("index", 0)
                        if raw is None or raw == "":
                            if type(index) is not int or not 0 <= index <= 2**31 - 1:
                                continue
                            log = (*_LIVE, delegation.name, "task-%d.log" % index)
                        else:
                            log = _source_parts(self.home, raw, _LIVE)
                        if log is None:
                            continue
                        if started > newest:
                            candidates.clear()
                            newest = started
                        candidates.add(log)
        except OSError:
            return None
        if not candidates:
            return None
        log = min(candidates, key="/".join)
        rows = _tail_file(self.home, log, lines)
        if not rows:
            return None
        result = self._result("live_log", log, rows, self._step(entry))
        if len(candidates) > 1:
            result["candidates"] = len(candidates)  # equal-newest matches: the pick is ambiguous
        return result

    def _session_tail(self, session: Optional[str], lines: int) -> Optional[List[str]]:
        """Read bounded user/assistant text from the fixed profile database, including live WAL."""
        if not isinstance(session, str) or not session:
            return None
        connection = open_state_db(self.home)
        if connection is None:
            return None
        try:
            with closing(connection):
                # Slice the blob in SQLite to bound materialization in Python, not SQLite's page I/O.
                rows = connection.execute(
                    "SELECT role, substr(CAST(content AS BLOB), 1, ?) FROM messages"
                    " WHERE session_id = ? COLLATE BINARY"
                    " AND role IN ('user', 'assistant') AND typeof(content) = 'text' AND content != ''"
                    " ORDER BY id DESC LIMIT ?", (MAX_DB_TEXT_BYTES + 1, session, lines)).fetchall()
        except sqlite3.Error:
            return None
        return [scrub.clean("[%s] %s" % (role, text), MAX_LINE)
                for role, value in reversed(rows) if (text := _db_text(value)).strip()]

    def _step(self, entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        parts = _source_parts(self.home, entry.get("step_path"), _LIVE)
        if parts is None:
            return None
        data = _manifest(self.home, parts)
        if not data:
            return None
        projection: Dict[str, Any] = {"path": scrub.clean(str(self.home.joinpath(*parts)), MAX_PATH)}
        tasks = data.get("tasks")
        if isinstance(tasks, list):
            projection["tasks"] = []
            for item in tasks[:10]:
                if not isinstance(item, dict):
                    continue
                index = item.get("index")
                projection["tasks"].append({
                    "index": index if type(index) is int and 0 <= index <= 2**31 - 1 else None,
                    "status": scrub.clean(item.get("status"), MAX_LINE) or None,
                    "exit_reason": scrub.clean(item.get("exit_reason"), MAX_LINE) or None,
                })
        return projection
