"""Harness processes (REQ-002, REQ-019, REQ-029, REQ-030).

Each run is a child in its own process group with the scrubbed child env; its stdout is read line by
line so idle and hard timeouts (from spawn) can be watched; a bounded stderr tail is kept in memory, redacted,
for a verdict without a result (never stored). stdin writes are bounded and cancellable, so a harness that
stops reading never holds a step or a stop. A stop ends the whole group: SIGTERM, then SIGKILL after a grace
period, well inside 10 s. Groups a previous Hermes left are `ownership`'s; the step records live in `store`.
"""

from __future__ import annotations

import contextlib
import os
import queue
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .adapters import Event, Launch
from .api import StepSpec
from .observe import mask
from .outcome import (
    EXIT_FAILED as EXIT_FAILED,
)
from .outcome import (
    EXIT_REFUSED as EXIT_REFUSED,
)
from .outcome import (
    EXIT_STOPPED as EXIT_STOPPED,
)
from .outcome import (
    EXIT_TIMEOUT as EXIT_TIMEOUT,
)
from .outcome import (
    Outcome,
)
from .ownership import STOP_GRACE, kill_groups
from .process_exit import _exited

IDLE_DEFAULT = 1800  # s of silence that end a step with no idle timeout: no unattended step may wait forever
WRITE_TIMEOUT = 30.0  # s one stdin message may take before it is given up (and stdin closed)
ABORT_WAIT = 1.0  # s for the abort line (`Launch.abort`) and an orderly exit before a stop signals the group
WRITE_TICK = READ_TICK = 0.1  # s between checks for a cancelled write or a closing reader
LEASE_TICK = 15.0  # s between fenced lease-only liveness checks; never progress
STDERR_TAIL = 4096  # bytes of stderr kept (in memory only) for a verdict without a result
_EOF = object()


@dataclass(frozen=True)
class Extras:
    """What a process hook adds to a run: env variables and CLI flags (MCP config, denials, ...)."""

    env: dict[str, str] = field(default_factory=dict)
    args: tuple[str, ...] = ()


Hook = Callable[[StepSpec], Extras]


class Run:
    """One harness process and its one lifecycle owner: the group is signalled (`stop`, `finish`) only while
    the leader is unreaped, so its pgid cannot name another group, and only `finish` reaps it, after the final
    group signal. Liveness checks never reap the process. stdout and stderr are
    read by reader threads that never block a close; the first message is sent by `feed` once the caller has
    published the run, within the hard deadline that starts at spawn."""

    def __init__(self, launch: Launch, cwd: Path, env: dict, hard: int | None = None):
        self.launch = launch
        self.proc = subprocess.Popen(launch.argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, start_new_session=True)
        stdin = self.proc.stdin
        assert stdin is not None  # Popen above always requests PIPE
        self.stdin = stdin
        self.spawned = time.monotonic()
        self.deadline = self.spawned + hard if hard else None
        os.set_blocking(self.stdin.fileno(), False)
        self.lines: queue.Queue = queue.Queue()
        self.stopped = self.undelivered = False
        self._err, self._partial, self._err_cut = bytearray(), b"", False
        self._write_lock, self._stop_lock, self._life = threading.Lock(), threading.Lock(), threading.Lock()
        self._cancel = threading.Event()  # set by a stop or the end of a turn: a pending write gives up
        self._closing = threading.Event()  # set by close: the readers stop
        self._reaped = self._killed = False
        self._readers = [threading.Thread(target=self._read, args=(self.proc.stdout, self._out_chunk, self._out_end),
                                          daemon=True),
                         threading.Thread(target=self._read, args=(self.proc.stderr, self._err_chunk, lambda: None),
                                          daemon=True)]
        for reader in self._readers:
            reader.start()

    def _read(self, stream, chunk: Callable[[bytes], None], end: Callable[[], None]) -> None:
        fd = stream.fileno()
        try:
            while not self._closing.is_set():
                if not select.select([fd], [], [], READ_TICK)[0]:
                    continue
                data = os.read(fd, 1 << 16)
                if not data:
                    break
                chunk(data)
        except (OSError, ValueError):
            pass
        finally:
            end()  # always: a reader that failed still ends the stream
            with contextlib.suppress(OSError):
                stream.close()

    def _out_chunk(self, data: bytes) -> None:
        *complete, self._partial = (self._partial + data).split(b"\n")
        for line in complete:
            self.lines.put(line.decode("utf-8", "replace") + "\n")

    def _out_end(self) -> None:
        if self._partial:
            self.lines.put(self._partial.decode("utf-8", "replace"))
        self.lines.put(_EOF)

    def _err_chunk(self, data: bytes) -> None:
        self._err += data
        if len(self._err) > STDERR_TAIL:
            del self._err[:-STDERR_TAIL]
            self._err_cut = True

    def stderr_tail(self) -> str:
        """The last STDERR_TAIL bytes of stderr, masked by the redactor (never stored, only used for the verdict).
        A tail that was cut loses its whole partial first line before masking: the redactor cannot know a secret
        whose field name was cut off."""
        raw = bytes(self._err)
        if self._err_cut:
            raw = raw[raw.find(b"\n") + 1:] if b"\n" in raw else b""
        return mask(raw.decode("utf-8", "replace").strip())[-STDERR_TAIL:]

    def exited(self) -> bool:
        """The leader has exited (it stays unreaped until `finish`)."""
        with self._life:
            if self._reaped:
                return True
            return _exited(self.proc.pid)

    def _signal(self, sig: int) -> None:
        with self._life:
            if not self._reaped:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.proc.pid, sig)

    def feed(self, first: str | None) -> bool:
        """Send the first message, or close stdin when the harness takes none; False when it was not delivered
        (`undelivered` then says so, unless a stop cancelled it)."""
        delivered = first is None or self.write(first)
        if not delivered and not self._cancel.is_set():
            self.undelivered = True
        if first is None or not delivered:
            self.close_input()
        return delivered

    def write(self, line: str, timeout: float = WRITE_TIMEOUT, wait: bool = True) -> bool:
        """Deliver one stdin line within `timeout` and the hard deadline; False when the process does not take
        it (stdin is then closed, since a half-written line cannot be finished), has exited, a stop or turn
        end cancelled the write, or (`wait` false) another write is pending."""
        data = (line + "\n").encode()
        deadline = min(time.monotonic() + timeout, self.deadline or float("inf"))
        if not self._write_lock.acquire(blocking=wait):
            return False
        try:
            if self.stdin.closed or self._cancel.is_set() or self.exited():
                return False
            fd = self.stdin.fileno()
            while data:
                if self._cancel.is_set() or time.monotonic() >= deadline:
                    self._close()
                    return False
                if not select.select([], [fd], [], WRITE_TICK)[1]:
                    continue
                try:
                    data = data[os.write(fd, data):]
                except BlockingIOError:
                    continue
                except OSError:
                    self._close()
                    return False
            return True
        finally:
            self._write_lock.release()

    def close_input(self) -> None:
        """Close stdin; a write still waiting is cancelled first."""
        self._cancel.set()
        with self._write_lock:
            self._close()

    turn_done = close_input  # a turn ended: the harness answers what it has read, then exits; later sends queue

    def _close(self) -> None:
        with contextlib.suppress(OSError):
            self.stdin.close()

    def stop(self) -> None:
        """SIGTERM the group, give the leader STOP_GRACE to exit, then SIGKILL what is left of the group. Never
        reaps; a second stop waits for the first and then has nothing left to do. A harness with an abort line gets
        it and stdin EOF first and ABORT_WAIT to settle and exit, unless a write is pending (never waited behind)."""
        abort = self.launch.abort if not self.stopped else None
        self.stopped = True
        if abort and self.write(abort, ABORT_WAIT, wait=False):
            self._close()
            until = time.monotonic() + ABORT_WAIT
            while time.monotonic() < until and not self.exited():
                time.sleep(0.05)
        self._cancel.set()
        with self._stop_lock:
            if self._killed:
                return
            self._signal(signal.SIGTERM)
            until = time.monotonic() + STOP_GRACE
            while time.monotonic() < until and not self.exited():
                time.sleep(0.05)
            self._signal(signal.SIGKILL)
            self._killed = True

    def finish(self, timeout: float) -> int:
        """Wait up to `timeout` for the leader, stop it past that; then the final group signal (a descendant that
        let go of stdout dies with the step) and only then the reap."""
        deadline = time.monotonic() + timeout
        while not self.exited():
            if time.monotonic() >= deadline:
                self.stop()
                break
            time.sleep(0.05)
        with self._life:
            if not self._reaped:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.proc.pid, signal.SIGKILL)
                kill_groups(self.launch.groups)  # the harness's detached shells: their own groups, left behind
                self.proc.wait()
                self._reaped = True
        return self.proc.returncode

    def close(self) -> None:
        """End the run whatever happened: the leader, its descendants, the pipes. Never waits on a reader: one
        held up by a descendant outside the group gives up within READ_TICK."""
        if not self._reaped:
            self.finish(0)
        self._cancel.set()
        self._closing.set()
        self._close()
        for reader in self._readers:
            reader.join(READ_TICK * 5)




def collect(run: Run, launch: Launch, live: bool, idle: int | None, hard: int | None,
            on_event: Callable[[Event], None], *, watch_idle: bool = True,
            lease: Callable[[], None] | None = None) -> Outcome:
    """Read the run to its end; a stall past `idle` (IDLE_DEFAULT when None) or a run past `hard` seconds stops
    it. The hard deadline is checked before every line, so a harness that never stops printing still ends."""
    idle = IDLE_DEFAULT if idle is None else idle
    out, started = Outcome(session_id=launch.session_id), run.spawned  # the hard clock starts at spawn
    idle_deadline = time.monotonic() + idle
    lease_deadline = time.monotonic() + LEASE_TICK
    while True:
        if lease is not None and not run.stopped and time.monotonic() >= lease_deadline:
            if not run.exited():
                lease()
            lease_deadline = time.monotonic() + LEASE_TICK
        if hard and not run.stopped and time.monotonic() >= started + hard:
            out.timed_out = True
            run.stop()
        deadlines = ([idle_deadline] if watch_idle else []) + ([started + hard] if hard else [])
        if lease is not None:
            deadlines.append(lease_deadline)
        waits = [deadline - time.monotonic() for deadline in deadlines]
        timeout = STOP_GRACE if run.stopped else max(0.0, min(waits, default=READ_TICK))
        try:
            line = run.lines.get(timeout=timeout)
        except queue.Empty:
            if run.stopped:  # a stopped group whose stdout is still held open elsewhere
                break
            if (watch_idle and time.monotonic() >= idle_deadline) or (hard and time.monotonic() >= started + hard):
                out.timed_out = True
                run.stop()
            continue
        if line is _EOF:
            break
        event = launch.parse(line)
        if event is None:
            idle_deadline = time.monotonic() + idle
            continue
        if event.kind == "rpc_state":
            if watch_idle and not run.stopped and time.monotonic() >= idle_deadline:
                out.timed_out = True
                run.stop()
            continue
        out.session_id = event.session_id or out.session_id
        out.model = event.model or out.model
        out.resets_at = event.resets_at if event.kind == "limit" else out.resets_at
        if event.kind == "result":
            out.result = event
            out.tokens = (out.tokens or 0) + event.tokens if event.tokens is not None else out.tokens
            if live:
                run.turn_done()
        on_event(event)
        idle_deadline = time.monotonic() + idle
    out.returncode = run.finish(STOP_GRACE)
    out.stopped = run.stopped and not out.timed_out
    out.undelivered, out.stderr = run.undelivered and out.result is None, run.stderr_tail()
    return out
