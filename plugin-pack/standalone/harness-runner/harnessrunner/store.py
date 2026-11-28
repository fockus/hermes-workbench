"""Step records under `$HERMES_HOME/harness/` (REQ-029, REQ-030).

One JSON record per task in `sessions/` (0600): harness, session id, state, process group and the step,
so a restarted Hermes can resume a step by its session id; one claim per running step in `claims/`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from hermes_constants import get_hermes_home

from .api import StepSpec


def harness_dir(name: str) -> Path:
    path = get_hermes_home() / "harness" / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def task_key(task_id: str) -> str:
    """A file name for a task id: readable prefix plus a hash, so no id can escape the directory."""
    readable = re.sub(r"[^A-Za-z0-9_-]", "_", task_id)[:48]
    return "%s-%s" % (readable, hashlib.sha256(task_id.encode()).hexdigest()[:12])


class SessionStore:
    """One JSON record per task (0600): harness, session id, state, process group and the step."""

    def path(self, task_id: str) -> Path:
        return harness_dir("sessions") / (task_key(task_id) + ".json")

    def load(self, task_id: str) -> dict | None:
        try:
            return json.loads(self.path(task_id).read_text())
        except (OSError, ValueError):
            return None

    def load_for_admission(self, task_id: str) -> dict | None:
        target = self.path(task_id)
        try:
            entry = target.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError("step record is unreadable") from exc
        if not stat.S_ISREG(entry.st_mode):
            raise ValueError("step record is unreadable")
        try:
            record = json.loads(target.read_text())
        except (OSError, ValueError, RecursionError) as exc:
            raise ValueError("step record is unreadable") from exc
        if not isinstance(record, dict):
            raise ValueError("step record is unreadable")
        return record

    def records(self) -> list[dict]:
        """Every recorded step, the most recently updated first."""
        found = []
        for path in harness_dir("sessions").glob("*.json"):
            try:
                found.append(json.loads(path.read_text()))
            except (OSError, ValueError):
                continue
        return sorted(found, key=lambda record: record.get("updated") or 0, reverse=True)

    def save(self, task_id: str, unless: tuple[str, ...] = (), expect: dict | None = None, **fields) -> bool:
        """Merge `fields` into the record: one locked read-merge-write (a short per-task lock, not the claim)
        through a temporary file of its own. With `unless`, nothing is written while the record is in one of
        those states (a stop is never overwritten by a pause or a launch); with `expect`, only while the record
        still holds those values (a compare-and-set); returns whether it was written."""
        target = self.path(task_id)
        with _locked(target.with_suffix(".lock")):
            current = self.load(task_id) or {}
            if current.get("state") in unless or any(current.get(k) != v for k, v in (expect or {}).items()):
                return False
            record = {**current, **fields, "task_id": task_id, "updated": time.time()}
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as fh:
                    json.dump(record, fh, default=str)
                os.replace(tmp, target)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        return True


@contextlib.contextmanager
def _locked(path: Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def spec_record(step: StepSpec) -> dict:
    return {k: str(v) if isinstance(v, Path) else v for k, v in dataclasses.asdict(step).items()}


def spec_from_record(data: dict) -> StepSpec:
    paths = {"step_file", "cwd", "mb_path"}
    return StepSpec(**{k: Path(v) if k in paths else v for k, v in data.items()})


def reserve_standalone(task_id):
    claim = Claim(task_id)
    try:
        store = SessionStore()
        if store.load_for_admission(task_id) is not None:
            raise ValueError('standalone step %s is already recorded' % task_id)
        if not store.save(task_id, mode='standalone', state='reserved'):
            raise ValueError('standalone step %s is already recorded' % task_id)
    finally:
        claim.release()


def register_standalone_owner(task_id: str, pid: int) -> None:
    saved = SessionStore().save(
        task_id,
        expect={
            'mode': 'standalone',
            'state': 'reserved',
            'standalone_owner_pid': None,
        },
        standalone_owner_pid=pid,
    )
    if not saved:
        raise ValueError('standalone step %s is not reserved' % task_id)


def standalone_owner_matches(record, pid):
    return bool(
        record
        and record.get('mode') == 'standalone'
        and record.get('state') == 'reserved'
        and record.get('standalone_owner_pid') == pid
    )


class Claim:
    """The one owner of a step across Runners and processes: an exclusive, non-blocking flock on
    `claims/<task>.lock`, held while a Runner runs or resumes the step. The OS drops it when the owner dies,
    so a restarted Hermes can take the step over; while the owner lives, nobody else can."""

    def __init__(self, task_id: str):
        self._fd: int | None = os.open(harness_dir("claims") / (task_key(task_id) + ".lock"),
                                       os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._fd)
            raise ValueError("step %s is running in another Runner" % task_id) from None

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
