"""The Runner facade: the HarnessRunner every caller uses (design.md § Interfaces, D-02, D-03).

`run_step` claims the step (one owner across Runners and processes, `store.Claim`; refused while a harness of
an earlier owner still runs), checks the bank's policy, snapshots the tree, then routes the step (`fallback`)
through attempts (`prepare`). Before every launch the record is checked for a stop; a stalled run is stopped and resumed once, then failed (REQ-019). Text sent to a live
harness goes to its stdin after the first message, otherwise it is queued and delivered through a resume
when the run ends (`live`, REQ-003); `stop` ends the process tree or a pause, also one a dead Runner left
(REQ-030); `resume` continues a step from its recorded session id, also after a restart, and honours a
recorded pause and its route (REQ-029). Every step, also one that broke, is checked by the git backstop and
gets one ledger line before its claim is released (REQ-011 … REQ-013, REQ-028). Waits use the injected
`clock` and `sleep`; exception diagnostics are redacted.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import traceback
import uuid
import weakref
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Protocol, TypedDict, cast

from . import backstop, fallback, guard, limits, observe, stale, uc
from .adapters import Event, get_adapter
from .adapters.pi import PiAdapter
from .api import StepResult, StepSpec
from .fallback import RESUME_PROMPT
from .kanban import KanbanGrant
from .live import STOPPED, Live, final_state
from .prepare import failed, prepare
from .process import EXIT_FAILED, EXIT_REFUSED, EXIT_STOPPED, EXIT_TIMEOUT, Hook
from .profiles import is_oauth_only, load_profile, resolve_model
from .store import (
    Claim,
    SessionStore,
    spec_from_record,
    spec_record,
    standalone_owner_matches,
)

logger = logging.getLogger(__name__)
MODES = ("steer", "queue", "interrupt")
PI_STATE_TIMEOUT = 1.0  # seconds to wait for the writer and write of a Pi state probe
Observer = Callable[[str, Event], None]
_RUNNERS: weakref.WeakSet = weakref.WeakSet()  # every Runner of this process, for the harness_* tools


class _ModeFields(TypedDict, total=False):
    mode: str
    kanban_bound: bool


class _RunTracker(Protocol):
    def load(self, task: str) -> dict | None: ...
    def save(self, task: str, **fields) -> bool: ...
    def observe(self, event: Event) -> None: ...
    def finished(self) -> None: ...


class Runner:
    def __init__(self, hooks: Sequence[Hook] = (), observers: Sequence[Observer] = (),
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.clock, self.sleep = clock, sleep
        self.progress = observe.Progress()  # console, stream log, kanban; the cost ledger (REQ-028)
        self.hooks, self.observers = [*hooks, uc.hook], [self.progress, *observers]  # uc last: its HR_UC_* win
        self.sessions = SessionStore()
        self._active: dict[str, Live] = {}
        self._executors: dict[str, str] = {}  # lane -> model family of its last executor (REQ-015)
        self._lock = threading.Lock()
        _RUNNERS.add(self)

    def running(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._active

    def pi_state(self, task_id: str, request_id: str, *, heartbeat: tuple[str, str] | None = None) -> dict:
        with self._lock:
            active = self._active.get(task_id)
        if active is None:
            raise ValueError("no live Pi step %s" % task_id)
        with active.lock:
            run, adapter = active.run, active.adapter
            if active.stopped or run is None or not isinstance(adapter, PiAdapter):
                raise ValueError("no live Pi step %s" % task_id)

        def write(line: str) -> bool:
            if not active.writing.acquire(timeout=PI_STATE_TIMEOUT):
                return False
            try:
                with active.lock:
                    if active.stopped or active.run is not run:
                        return False
                if heartbeat is not None:
                    attempt, session = heartbeat
                    record = self.sessions.load(task_id) or {}
                    if (run.launch.session_id != session or record.get("heartbeat_attempt") != attempt
                            or record.get("pgid") != run.proc.pid):
                        return False
                    if active.grant is not None:
                        active.grant.check_current()
                return run.write(line, timeout=PI_STATE_TIMEOUT, wait=False)
            finally:
                active.writing.release()

        return adapter.get_state(run.launch, request_id, write)

    def run_step(self, step: StepSpec, *, standalone: bool = False,
                 _kanban: KanbanGrant | None = None) -> StepResult:
        claim = Claim(step.task_id)
        try:
            loaded = self.sessions.load_for_admission(step.task_id)
            record = loaded or {}
            if _kanban is not None:
                if type(_kanban) is not KanbanGrant or standalone or record:
                    raise ValueError("Kanban launch requires a fresh native step and a private grant")
                _kanban.begin(step)
            elif record.get("kanban_bound"):
                raise ValueError("Kanban-bound step cannot relaunch")
            if standalone:
                if step.harness != 'pi' or step.session_id is not None:
                    raise ValueError('standalone requires a new Pi step')
                if record:
                    if not standalone_owner_matches(record, os.getpid()):
                        raise ValueError(
                            'standalone step %s is already recorded' % step.task_id
                        )
                else:
                    raise ValueError(
                        'standalone step %s is not reserved' % step.task_id
                    )
            elif record.get('mode') == 'standalone':
                raise ValueError("standalone step cannot run natively")
            if step.session_id and record.get("single_attempt") is True:
                claim.release()
                return failed(step, "OAuth-only step cannot resume", EXIT_REFUSED)
            stale.refuse_earlier_owner(step.task_id, record)
            uc.clear(step.task_id)  # a new run; a resume keeps the marker of the attempt it continues
        except BaseException:
            claim.release()
            raise
        return self._run(step, claim, standalone=standalone, _kanban=_kanban)

    def _run(self, step: StepSpec, claim: Claim, until: float | None = None, saved: dict | None = None,
             standalone: bool = False, _kanban: KanbanGrant | None = None) -> StepResult:
        """The claimed step to its end; `until` and `saved` are a recorded pause and its route. A reviewer only
        reads, whatever `read_only` says: decided once, before the snapshot, for every launch and fallback."""
        step = replace(step, read_only=True) if step.role == "reviewer" else step
        task, started, generation = step.task_id, self.clock(), uuid.uuid4().hex
        try:
            with self._lock:
                active = self._active[task] = Live(grant=_kanban)
            mode_fields: _ModeFields = {"mode": "standalone"} if standalone else {}
            if _kanban is not None:
                mode_fields = {"kanban_bound": True}
            self.sessions.save(task, state="starting", generation=generation, pgid=None, heartbeat_attempt=None,
                               **mode_fields)
            if _kanban is None:
                self.progress.start(step)
            else:
                self.progress.start(step, board_writes=False)
            result, snap = None, None
            try:
                protected = guard.protected_paths(step.mb_path)
                snap = backstop.before(step.cwd, step.read_only, protected)
                if until is not None and not self._pause(active, step, until, saved or {}):
                    result = failed(step, "stopped", EXIT_STOPPED)
                elif standalone or _kanban is not None:
                    result, _ = self._attempt(step, active, protected, standalone=standalone)
                else:
                    avoid = (saved or {}).get("avoid") if saved else (
                        self._executors.get(step.lane) if step.role == "reviewer" else None)
                    result = fallback.route(step, lambda current: self._attempt(current, active, protected),
                                            lambda current, at, state: self._pause(active, current, at, state),
                                            self.clock, avoid, saved)
            except guard.PolicyError as exc:
                result = self._failed(step, "%s not started: %s" % (step.harness, exc), EXIT_REFUSED)
            except Exception as exc:  # a bug after spawn still gets cleanup, the guard and its ledger line
                result = self._broken(step, exc)
            if snap is not None:
                try:
                    result = self._guarded(task, snap, result)
                except Exception as exc:  # an inspection that broke proves nothing: the step failed
                    result = self._broken(step, exc, result)
            # an attempt refused before any launch leaves "starting", which the next owner could not verify
            self.sessions.save(task, expect={"generation": generation, "state": "starting"},
                               state=final_state(result.exit_status), exit_status=result.exit_status)
            if step.role == "executor":
                self._executors[step.lane] = limits.family(result.harness, result.model)
            self.progress.finish(step, result, self.clock() - started)
            return result
        finally:
            with self._lock:
                self._active.pop(task, None)
            claim.release()  # last: nobody else may start the step while this one still writes its records

    def _failed(self, step: StepSpec, reply: str, status: int) -> StepResult:
        self.sessions.save(step.task_id, state="failed", exit_status=status, pgid=None)
        return failed(step, reply, status)

    def _broken(self, step: StepSpec, exc: Exception, result: StepResult | None = None) -> StepResult:
        """A runner bug: logged and reported redacted (a profile's source line can carry a secret)."""
        logger.error("harness step %s failed: %s", observe.mask(step.task_id),
                     observe.mask("".join(traceback.format_exception(exc))))
        reply = observe.mask("harness-runner error: %s: %s" % (type(exc).__name__, exc))
        if result is None:
            return self._failed(step, reply, EXIT_FAILED)
        self.sessions.save(step.task_id, state="failed", exit_status=result.exit_status or EXIT_FAILED)
        return replace(result, reply=reply, exit_status=result.exit_status or EXIT_FAILED)

    def _attempt(self, step: StepSpec, active: Live,
                 protected: tuple[str, ...], standalone: bool = False) -> tuple[StepResult, limits.Failure | None]:
        """One harness run of the step (with its own timeouts and resumes); a failure comes back classified."""
        ready = (prepare(step, self.hooks, protected, pinned_model=active.grant.model) if active.grant is not None
                 else prepare(step, self.hooks, protected))
        single_attempt = active.grant is not None or is_oauth_only(ready.profile, ready.base["model"])
        if standalone and not single_attempt:
            return failed(step, "standalone requires Pi OAuth-only", EXIT_REFUSED), None
        if single_attempt and step.session_id:
            return failed(step, "OAuth-only step cannot resume", EXIT_REFUSED), None
        if ready.refused is not None:
            if single_attempt:
                return ready.refused[0], None
            return ready.refused
        if single_attempt and not self.sessions.save(
                step.task_id, unless=STOPPED, single_attempt=True, spec=spec_record(step)):
            return failed(step, "stopped", EXIT_STOPPED), None
        active.adapter = get_adapter(step.harness)
        tracker = None if standalone else (_heartbeat_tracker(self.sessions, step) if active.grant is None
                                            else _heartbeat_tracker(self.sessions, step, grant=active.grant))
        if active.grant is not None and getattr(tracker, "grant", None) is not active.grant:
            raise ValueError("Kanban launch requires its durable receipt tracker")
        try:
            def observed(task, event, pinned):
                if tracker is not None:
                    tracker.observe(event)
                self._observe(task, event, pinned)

            sessions = self.sessions if tracker is None else cast(SessionStore, tracker)
            result, out = active.drive(step, ready, sessions, observed, single_attempt=single_attempt)
        finally:
            if tracker is not None:
                tracker.finished()
        if single_attempt or out is None or result.exit_status in (0, EXIT_STOPPED, EXIT_TIMEOUT):
            return result, None
        return result, limits.classify(ready.profile, result.reply, out.resets_at, self.clock())

    def _pause(self, active: Live, selected: StepSpec, until: float, route: dict) -> bool:
        """Record the attempt the pause will resume and its route (one write, never over a stop), then wait on
        the injected clock; False, recorded as stopped, when a stop came from here or from another Runner."""
        task = selected.task_id
        if self.sessions.save(task, unless=STOPPED, state="paused", resumes_at=until, harness=selected.harness,
                              pgid=None, session_id=selected.session_id, spec=spec_record(selected), route=route) \
                and fallback.wait_until(until, self.clock, self.sleep, lambda: active.stop_requested(self.sessions, task)):
            return True
        self.sessions.save(task, state="stopped", exit_status=EXIT_STOPPED, resumes_at=None)
        return False



    def _guarded(self, task: str, snap: backstop.Snapshot, result: StepResult) -> StepResult:
        found = backstop.violations(snap)
        if not found:
            return result
        status = result.exit_status or EXIT_FAILED
        self.sessions.save(task, state="failed", exit_status=status)
        reply = "guard: %s" % "; ".join(found) + ("\n\n" + result.reply if result.reply else "")
        return replace(result, reply=reply, exit_status=status)


    def _observe(self, task: str, event: Event, pinned: str | None) -> None:
        if event.kind == "uc":
            uc.relay(task, (event.raw or {}).get("relay", ()))
        if event.kind == "session" and event.session_id and event.session_id != pinned:
            self.sessions.save(task, session_id=event.session_id)  # at once: a restart may come any time
        for observer in self.observers:
            try:
                observer(task, event)
            except Exception as exc:  # an observer must never break a running step
                logger.error("harness observer failed for %s: %s", observe.mask(task),
                             observe.mask("".join(traceback.format_exception(exc))))

    def send(self, task_id: str, text: str, mode: str) -> None:
        if mode not in MODES:
            raise ValueError("send mode %r is not one of %s" % (mode, MODES))
        with self._lock:
            active = self._active.get(task_id)
        if active is None:
            raise ValueError("step %s is not running" % task_id)
        active.send(task_id, text, mode)

    def stop(self, task_id: str) -> None:
        """Stop the step: here, or through its record (a pause, or a group proven to be the step's own)."""
        with self._lock:
            active = self._active.get(task_id)
        if active is not None:
            with active.lock:
                active.stopped, run = True, active.run
            if run is not None:
                run.stop()
            return
        record = self.sessions.load(task_id)
        if record is None:
            raise ValueError("unknown step %s" % task_id)
        stale.stop_record(self.sessions, task_id, record)

    def resume(self, task_id: str) -> StepResult:
        claim = Claim(task_id)  # refused while a live owner runs the step, here or in another process
        try:
            record = self.sessions.load_for_admission(task_id)
            if record and record.get("kanban_bound"):
                raise ValueError("Kanban-bound step cannot resume")
            if record and record.get("mode") == "standalone":
                raise ValueError("standalone step cannot resume")
            if not record or not record.get("spec"):
                raise ValueError("no step recorded for %s" % task_id)
            step = spec_from_record(record["spec"])
            origin = (record.get("route") or {}).get("origin")
            if record.get("single_attempt") is True or _oauth_only_step(step) or (
                    origin is not None and _oauth_only_step(spec_from_record(origin))):
                raise ValueError("OAuth-only step cannot resume")
            paused = record.get("state") == "paused"
            if not paused and not record.get("session_id"):
                raise ValueError("no session id recorded for step %s" % task_id)
            stale.end_earlier_owner(task_id, record)
            step = step if paused else replace(step, session_id=record["session_id"], prompt=RESUME_PROMPT)
        except BaseException:
            claim.release()
            raise
        return self._run(step, claim, until=record.get("resumes_at") if paused else None,
                         saved=record.get("route") if paused else None)


def _heartbeat_tracker(sessions: SessionStore, step: StepSpec,
                       grant: KanbanGrant | None = None) -> _RunTracker | None:
    try:
        from hermes_cli.plugins import get_plugin_manager

        manager = get_plugin_manager()
        for entry in manager._plugins.values():
            manifest = entry.manifest
            if entry.enabled and manifest.name == "heartbeat" and manifest.source in ("user", "bundled"):
                track = getattr(entry.module, "track_harness", None)
                if not callable(track):
                    return None
                return cast(_RunTracker | None, track(manager, sessions, step) if grant is None
                            else track(manager, sessions, step, grant=grant))
    except Exception:
        logger.debug("heartbeat integration unavailable", exc_info=True)
    return None


def _oauth_only_step(step: StepSpec) -> bool:
    if step.harness != "pi":
        return False
    profile = load_profile(step.harness, step.cwd)
    return is_oauth_only(profile, resolve_model(profile, step.model))




def runner_for(task_id: str) -> Runner | None:
    """The Runner of this process that is running `task_id` now, if any."""
    return next((runner for runner in list(_RUNNERS) if runner.running(task_id)), None)
