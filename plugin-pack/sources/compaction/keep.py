"""Keeping the history unchanged when the summary cannot fit the cap (REQ-015, Astra review round 1).

``history(engine, previous_summary, telemetry)`` records the attempt the way stock records an aborted
summary (``ContextCompressor._abort_on_summary_failure``): nothing dropped, no fallback, the attempt
aborted, and the previous summary back in place when this attempt still owns the summary work.
"""
from __future__ import annotations

from typing import Any, Optional

FAILURE_CLASS = "summary_over_cap"


def history(engine: Any, previous_summary: Optional[str], telemetry: Optional[dict] = None) -> None:
    from agent.conversation_compression import _caller_attempt_is_current

    engine._last_summary_dropped_count, engine._last_summary_fallback_used = 0, False
    engine._last_compress_aborted = True
    if telemetry is not None:
        telemetry["failure_class"] = FAILURE_CLASS
    if _caller_attempt_is_current(engine):
        engine._previous_summary = previous_summary
