"""One compaction attempt's own state, and the same-session concurrency guard (REQ-005, REQ-006, REQ-023).

- ``admit(engine)``: a context manager yielding the attempt's ``Attempt`` (its flash retry in flight and the
  terminal class of any summary failure it met), or None when the session is already compacting. The
  guard's owner is the compressor and the Hermes attempt generation it ran under; generations count per
  compressor instance, so only the same compressor's newer attempt passes a holder Hermes superseded
  (stock's working marker), and another clone of the session is always skipped.
- ``outermost()``: a context manager giving a summary operation entered outside ``admit`` (stock's prepared
  worker calls ``_generate_summary`` directly) one attempt of its own for all its nested calls.
- ``current()``: the calling attempt's state. It rides a ContextVar like stock's own attempt generation,
  so a superseded worker still inside its flash retry on another thread never changes what the recovery
  attempt sees, and stock's shared failure flags (cleared by its overload escalation) never decide alone.
"""
from __future__ import annotations

import contextlib
import contextvars
import threading
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

AUTH, NETWORK = "_last_summary_auth_failure", "_last_summary_network_failure"  # stock's flag names
TERMINAL = (AUTH, NETWORK)  # the failure classes that never become the placeholder (#29559)


@dataclass
class Attempt:
    retrying: bool = False
    keep_history: bool = False  # a summary that cannot fit the cap: the history stays unchanged
    source: list = field(default_factory=list)  # the history as it came in, before stock prunes any of it
    terminal: set = field(default_factory=set)  # stock flag names of the terminal failures this attempt met
    error_tails: list = field(default_factory=list)  # this attempt's failed-tool tails for its summary prompt


_CURRENT: contextvars.ContextVar[Optional[Attempt]] = contextvars.ContextVar("cq_compaction_attempt", default=None)
# Sessions with a compaction in flight -> (token, compressor, generation), shared by every clone in the
# process. Module-level rather than on the engine: clone_for_agent deep-copies the engine.
_RUNNING: dict = {}
_LOCK = threading.Lock()


def current() -> Attempt:
    """The calling attempt's state; a call outside ``admit`` (a direct summary call) gets a fresh one."""
    attempt = _CURRENT.get()
    return attempt if attempt is not None else Attempt()


@contextlib.contextmanager
def outermost() -> Iterator[Attempt]:
    """The running attempt, or a fresh one for this block (its flash retry and tails then stay one attempt's)."""
    attempt = _CURRENT.get()
    if attempt is not None:
        yield attempt
        return
    attempt = Attempt()
    reset = _CURRENT.set(attempt)
    try:
        yield attempt
    finally:
        _CURRENT.reset(reset)


@contextlib.contextmanager
def admit(engine: Any) -> Iterator[Optional[Attempt]]:
    from agent.conversation_compression import _COMPRESSOR_ATTEMPT_GENERATION, _working_attempt_is_current

    key = getattr(engine, "_session_id", None) or "engine-%x" % id(engine)
    token, generation = object(), _COMPRESSOR_ATTEMPT_GENERATION.get()
    with _LOCK:
        held = _RUNNING.get(key)
        superseded = (held is not None and held[1] is engine and generation and held[2] != generation
                      and not _working_attempt_is_current(engine, held[2]))
        admitted = held is None or superseded
        if admitted:
            _RUNNING[key] = (token, engine, generation)
    if not admitted:
        yield None
        return
    state = Attempt()
    reset = _CURRENT.set(state)
    try:
        yield state
    finally:
        _CURRENT.reset(reset)
        with _LOCK:
            if _RUNNING.get(key, (None,))[0] is token:  # a superseded holder never releases its successor
                del _RUNNING[key]
