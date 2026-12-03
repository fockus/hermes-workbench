"""What a running step takes from outside (REQ-003): steers, queued messages and an interrupt.

A live steer is written to the run's stdin only after the first message (the owner holds `writing` while it
publishes the run and feeds it), and the owner takes what is queued only while no steer is mid-write, so a
write that fails as the run ends is queued before the owner looks. When the step will run no more, the
owner closes it to sends under the same lock: a send that comes later is refused, never silently dropped.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from . import schema, stale, uc
from .adapters import Adapter, Event
from .api import StepResult, StepSpec
from .fallback import RESUME_PROMPT
from .kanban import KanbanGrant
from .ownership import process_start
from .prepare import Prepared
from .process import EXIT_STOPPED, EXIT_TIMEOUT, IDLE_DEFAULT, Outcome, Run, collect
from .store import SessionStore, spec_record

STOPPED = (stale.STOPPING, "stopped")  # record states no owner write may overwrite


def final_state(status: int) -> str:
    return "done" if status == 0 else "stopped" if status == EXIT_STOPPED else "failed"


def _finish(sessions: SessionStore, task: str, base: dict, reply: str, session: str | None, tokens: int | None, status: int) -> StepResult:
    sessions.save(task, state=final_state(status), exit_status=status, pgid=None)
    return StepResult(reply=reply, session_id=session or "", tokens=tokens, exit_status=status, **base)


@dataclass
class Live:
    grant: KanbanGrant | None = field(default=None, kw_only=True)
    adapter: Adapter | None = None
    run: Run | None = None
    queued: list[str] = field(default_factory=list)
    interrupt: str | None = None
    stopped: bool = False
    closed: bool = False  # the step runs no more: a send is refused
    writing: threading.Lock = field(default_factory=threading.Lock)  # held by a stdin writer, or the owner
    lock: threading.Lock = field(default_factory=threading.Lock)  # the fields above

    def take(self) -> str | None:
        """The follow-up message: an interrupt, else what was queued (joined); None when there is none."""
        with self.lock:
            follow = self.interrupt or "\n\n".join(self.queued) or None
            self.interrupt, self.queued = None, []
            return follow

    def unpublish(self) -> str | None:
        """The run ended: no steer may be mid-write when it is taken off, then what was sent meanwhile."""
        with self.writing:
            with self.lock:
                self.run = None
            return self.take()

    def close(self) -> str | None:
        """The step is ending: refuse later sends, unless something came meanwhile (returned, still open)."""
        with self.lock:
            follow = self.interrupt or "\n\n".join(self.queued) or None
            self.interrupt, self.queued = None, []
            self.closed = follow is None
            return follow

    def send(self, task_id: str, text: str, mode: str) -> None:
        with self.lock:
            if self.grant is not None:
                raise ValueError("Kanban-bound step refuses sends and queued follow-ups")
            if self.closed:
                raise ValueError("step %s is not running" % task_id)
            run = self.run
            if mode == "interrupt":
                self.interrupt = text if self.interrupt is None else self.interrupt + "\n\n" + text
            elif run is None or not self.adapter or not self.adapter.live:
                self.queued.append(text)
                return
        if mode == "interrupt" or run is None or self.adapter is None:
            if run is not None:
                run.stop()
            return
        line = self.adapter.message(text)
        with self.writing:  # after the first message; outside `lock`, so a slow harness never holds a stop
            written = self.run is run and run.write(line)
            if not written:
                with self.lock:
                    if self.closed:
                        raise ValueError("step %s ended before the message was delivered" % task_id)
                    self.queued.append(text)
                return
        confirm = getattr(self.adapter, "confirm", None)  # Pi answers each steer; a refusal goes back to the sender
        refusal = confirm(run.launch, line) if confirm else None
        if refusal:
            raise ValueError("step %s: %s" % (task_id, refusal))

    def drive(
        self,
        step: StepSpec,
        ready: Prepared,
        sessions: SessionStore,
        on_event: Callable[[str, Event, str | None], None],
        *,
        single_attempt: bool,
    ) -> tuple[StepResult, Outcome | None]:
        plan, env, base = ready.plan, ready.env, ready.base
        if plan is None or env is None or self.adapter is None:
            raise ValueError("a prepared adapter, plan and environment are required")
        task, timeouts, tokens = step.task_id, 0, None
        if self.grant is not None:
            single_attempt = True
            if plan.prompt != self.grant.prompt or (step.harness == "claude-code" and plan.prompt_file):
                raise ValueError("bound work must be sent only through first stdin, never argv")
        while True:
            launch = self.adapter.launch(plan)  # first: the stop check below is the last thing before the spawn
            if self.stopped or not sessions.save(task, unless=STOPPED, harness=step.harness, state="running",
                                                        session_id=plan.session_id, spec=spec_record(step),
                                                        resumes_at=None):
                self.close()  # a stop recorded since the last launch: never launch over it
                return _finish(sessions, task, base, "stopped", plan.session_id, tokens, EXIT_STOPPED), None
            if self.grant is not None:
                self.grant.before_spawn()
                self.grant.check_owner()
            run = Run(launch, step.cwd, env, step.hard_timeout)
            fed = False
            try:
                with self.writing:  # a steer waits for the first message
                    with self.lock:
                        self.run = run  # published before the first write: a stop always reaches the run
                    recorded = sessions.save(task, unless=STOPPED, session_id=launch.session_id,
                                                  pgid=run.proc.pid, started=process_start(run.proc.pid))
                    if self.stopped or not recorded:  # a stop that came between the check and the spawn
                        run.stop()
                    else:
                        if self.grant is not None:
                            self.grant.check_current()
                            self.grant.check_owner()
                        fed = run.feed(launch.stdin)
                if self.grant is None:
                    out = collect(run, launch, self.adapter.live, step.idle_timeout, step.hard_timeout,
                                  lambda event: on_event(task, event, launch.session_id))
                else:
                    out = collect(run, launch, self.adapter.live, step.idle_timeout, step.hard_timeout,
                                  lambda event, pinned=launch.session_id: on_event(task, event, pinned),
                                  watch_idle=False, lease=self.grant.refresh)
            finally:
                if self.grant is not None and not fed:
                    run.close_input()  # stop must not send a Pi abort before authorized stdin
                run.close()
                if self.grant is not None:
                    self.grant.settle(run.proc.pid, run.proc.returncode)
            session = out.session_id or plan.session_id
            tokens = out.tokens if tokens is None else tokens + (out.tokens or 0)
            follow = self.unpublish()
            if self.stop_requested(sessions, task):
                self.close()
                return _finish(sessions, task, base, "stopped", session, tokens, EXIT_STOPPED), out
            if out.timed_out:
                timeouts += 1
                if single_attempt or timeouts > 1 or not session:
                    self.close()
                    idle = IDLE_DEFAULT if step.idle_timeout is None else step.idle_timeout
                    stall = "the step stalled" if single_attempt else "the step stalled twice"
                    return _finish(sessions, task, base, "%s (idle %s s, hard %s s)"
                                        % (stall, idle, step.hard_timeout), session, tokens, EXIT_TIMEOUT), out
            follow = follow or (RESUME_PROMPT if out.timed_out else None) or (self.close() if session else None)
            if follow and session and not single_attempt:
                plan = replace(plan, session_id=session, prompt=follow)
                continue
            self.close()
            reply, status = out.verdict(plan.binary)
            reply, status, given_up = uc.verdict(plan.workdir, reply, status)  # `uc fail` fails the step
            if status == 0 and step.output_schema is not None:  # validated once, never retried
                assert out.result is not None
                structured, errors = schema.validate(step.output_schema, out.result.structured, reply)
                base = {**base, "structured": structured, "schema_errors": errors}
            # a given-up step is never classified: its reason is the harness's text, not a limit the harness hit
            return _finish(sessions, task, base, reply, session, tokens, status), None if given_up else out

    def stop_requested(self, sessions: SessionStore, task: str) -> bool:
        return self.stopped or (sessions.load(task) or {}).get("state") in STOPPED
