"""The step's fallback loop (REQ-015 … REQ-018, `limits`).

A usage limit or a refused login walks the fallback chain; when the chain is exhausted the step pauses
until the earliest reported reset and resumes that attempt's session; a 429 backs off. Pauses and
backoffs together are capped at `limits.MAX_WAITS`. `route` gets its dependencies explicitly: the attempt
to run, the pause (which records the attempt it will resume and the route so far, and waits on the Runner's
injected clock) and the model family a reviewer must avoid. The Pi profile is loaded only when the walk
reaches a Pi entry.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Literal, cast

from . import limits
from .api import StepResult, StepSpec
from .process import EXIT_STOPPED
from .profiles import load_profile
from .store import spec_from_record, spec_record

Harness = Literal["claude-code", "codex", "pi"]
RESUME_PROMPT = "Continue the step from where you stopped."
PAUSE_TICK = 5.0  # seconds per sleep while paused, so a stop ends a pause quickly
Attempt = Callable[[StepSpec], "tuple[StepResult, limits.Failure | None]"]
Pause = Callable[[StepSpec, float, dict], bool]  # (the attempt to resume, until, route state) -> False: stopped


def route(step: StepSpec, attempt: Attempt, pause: Pause, clock: Callable[[], float], avoid: str | None,
          saved: dict | None = None) -> StepResult:
    """Run the step; walk the fallback chain on a usage limit or refused login, then pause; back off a 429.
    `saved` is the route a recorded pause left (`state`): `step` is then the attempt it resumes, and the walk,
    its waits, tokens and provenance go on from there instead of starting over."""
    saved = saved or {}
    origin = spec_from_record(saved["origin"]) if saved.get("origin") else step
    entries = tuple(saved["left"]) if "left" in saved else load_profile(origin.harness, origin.cwd).fallback_chain
    chain = limits.Chain(entries, (origin.harness, origin.model), avoid, saved.get("tried"))
    current, used, tokens, waits = step, saved.get("used"), saved.get("tokens"), saved.get("waits", 0)
    limited: list[tuple[float, StepSpec, str | None]] = []
    while True:
        result, failure = attempt(current)
        tokens = result.tokens if tokens is None else tokens + (result.tokens or 0)
        kind, until = failure.kind if failure else None, None
        if failure is not None and kind in (limits.USAGE, limits.REFUSED):
            if kind == limits.USAGE and failure.resets_at is not None:
                limited.append((failure.resets_at, again(current, result), used))
            following = chain.next()
            if following:
                harness = cast(Harness, following[0])  # Chain entries are validated harness names
                current = replace(origin, harness=harness, model=following[1], session_id=None)
                used = "%s:%s" % following
                continue
            if limited:  # the chain is exhausted: pause until the earliest reported reset, then resume
                resets_at, current, used = min(limited, key=lambda item: item[0])
                until, limited = resets_at + limits.RESET_MARGIN, []
        elif kind == limits.RATE:
            until, current = clock() + limits.backoff(), again(current, result)
        if until is None or waits >= limits.MAX_WAITS:
            return replace(result, fallback_used=used, tokens=tokens)
        waits += 1
        state = {"origin": spec_record(origin), **chain.state(), "used": used, "tokens": tokens, "waits": waits,
                 "avoid": avoid}
        if not pause(current, until, state):
            return replace(result, reply="stopped", exit_status=EXIT_STOPPED, fallback_used=used, tokens=tokens)


def wait_until(until: float, clock: Callable[[], float], sleep: Callable[[float], None],
               stopped: Callable[[], bool]) -> bool:
    """Sleep until `until` on the injected clock; False when the step was stopped meanwhile."""
    while not stopped() and (left := until - clock()) > 0:
        sleep(min(left, PAUSE_TICK))
    return not stopped()


def again(step: StepSpec, result: StepResult) -> StepSpec:
    """The same step continued in its session; a fresh start when the harness reported none."""
    return replace(step, session_id=result.session_id, prompt=RESUME_PROMPT) if result.session_id else step
