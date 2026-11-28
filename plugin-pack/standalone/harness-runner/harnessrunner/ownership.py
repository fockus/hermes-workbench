"""Process groups a previous Hermes left running (REQ-029, REQ-030).

Such a group is not our child, so no handle keeps its identity: it is signalled only when its leader still has the
start time recorded at the spawn (one `ps`), so a group from before a reboot, whose pgid now names a stranger, is
never killed. `stop_group` reports whether the group is verifiably gone; a group that may still live keeps its
record.

ponytail: pid reuse within one boot is out of scope (AGR-022); a supervisor owning the group would close it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path

PS = "/bin/ps"
STOP_GRACE = 3.0  # seconds per signal; SIGTERM + SIGKILL stay below the 10 s stop limit
PS_TIMEOUT = 5.0
STOPPED, GONE, NOT_OURS = "stopped", "gone", "not ours"
UNVERIFIABLE, STILL_RUNNING = "ownership unverifiable", "still running"
PS_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}


def _ps(*args: str) -> str | None:
    """ps's output; None when it fails or prints nothing."""
    try:
        proc = subprocess.run([PS, *args], capture_output=True, text=True, timeout=PS_TIMEOUT, env=PS_ENV)
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = (proc.stdout or "").strip()
    return out if proc.returncode == 0 and out else None


def process_start(pid: int) -> str | None:
    """When `pid` started (ps lstart): with the pid it names one process, also across a reboot."""
    out = _ps("-o", "lstart=", "-p", str(pid))
    return " ".join(out.split()) if out else None  # the format records written before S-B hold


def written_this_boot(path: Path) -> bool:
    """`path` was last written after this boot began (pid 1's start, a few seconds after it: a file of those seconds
    counts as older); False when either time cannot be read, so a file that may predate a reboot never counts."""
    try:
        boot = time.mktime(time.strptime(process_start(1), "%a %b %d %H:%M:%S %Y"))
        return os.stat(path).st_mtime > boot + 1  # lstart drops the fraction of a second
    except (TypeError, ValueError, OSError, OverflowError):
        return False


def members(pgid: int) -> list[int] | None:
    """The live (non-zombie) processes of the group; None when ps cannot tell."""
    out = _ps("-A", "-o", "pid=,pgid=,stat=")
    if out is None:
        return None
    return [int(parts[0]) for parts in (line.split() for line in out.splitlines())
            if len(parts) >= 3 and parts[1] == str(pgid) and not parts[2].startswith("Z")]


def probe(pgid, started: str | None) -> str:
    """What a recorded group is now, without signalling it: STILL_RUNNING (its leader has the recorded start time,
    or the leader is gone or a zombie and live members remain), GONE, NOT_OURS or UNVERIFIABLE (ps could not tell)."""
    if type(pgid) is not int or pgid <= 1 or not started:
        return UNVERIFIABLE
    try:
        os.kill(pgid, 0)
    except ProcessLookupError:
        start = None
    except PermissionError:
        return NOT_OURS
    else:
        start = process_start(pgid)  # None for a leader that is a zombie or exits right now
    if start is not None:
        return STILL_RUNNING if start == started else NOT_OURS
    left = members(pgid)
    return UNVERIFIABLE if left is None else STILL_RUNNING if left else GONE


def stop_group(pgid: int) -> bool:
    """SIGTERM, wait, SIGKILL, wait; True only when no live member is left."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            break
        except PermissionError:  # macOS: only a zombie left, or a group that is not ours to signal
            pass
        until = time.monotonic() + STOP_GRACE
        while time.monotonic() < until:
            if members(pgid) == []:
                return True
            time.sleep(0.05)
    return members(pgid) == []


def stop_recorded(task_id: str, record: dict) -> str:
    """Stop a step record's group when it is still the step's (`probe`): STOPPED (verified gone), GONE or NOT_OURS;
    ValueError when the group may still live."""
    found = probe(record["pgid"], record.get("started"))
    if found == STILL_RUNNING:
        found = STOPPED if stop_group(record["pgid"]) else STILL_RUNNING
    if found in (UNVERIFIABLE, STILL_RUNNING):
        raise ValueError("step %s: process group %s %s: %s (check `ps -g %s`)" % (
            task_id, record["pgid"], "was not signalled" if found == UNVERIFIABLE else "did not end", found,
            record["pgid"]))
    return found


def _with_descendants(pgids: set[int]) -> set[int]:
    """`pgids` plus the group of every descendant of their members (one ps snapshot, taken before any signal): a
    child that moved to a group of its own (Playwright's detached webServer) ends with the shell that started it."""
    out = _ps("-A", "-o", "pid=,ppid=,pgid=")
    rows = [tuple(map(int, parts)) for parts in (line.split() for line in (out or "").splitlines())
            if len(parts) == 3 and all(p.isdigit() for p in parts)]
    children: dict[int, list[tuple[int, int]]] = {}
    for pid, ppid, pgid in rows:
        children.setdefault(ppid, []).append((pid, pgid))
    found, todo = set(pgids), [pid for pid, _, pgid in rows if pgid in pgids]
    seen = set(todo)
    while todo:
        for pid, pgid in children.get(todo.pop(), ()):
            if pid not in seen:
                seen.add(pid)
                found.add(pgid)
                todo.append(pid)
    return found


def kill_groups(path: Path | None) -> None:
    """SIGKILL every group a harness's own detached shells recorded in `path` (`Launch.groups`: one pgid per line),
    then drop the file. The harness runs as the user without a sandbox and could signal these itself, so the file
    grants nothing; pgid 0 and 1 and the runner's own group are skipped.
    ponytail: a shell that ended early frees its pgid for reuse within the step (pid reuse, AGR-022); a harness
    whose shells stay in its own group would close it."""
    if path is None:
        return
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        os.unlink(path)
    except OSError:
        return
    tokens = data[:data.rfind(b"\n") + 1].split()  # a line still being written is cut: never a stranger's pgid
    for pgid in _with_descendants({int(t) for t in tokens if t.isdigit()}) - {0, 1, os.getpgrp()}:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
