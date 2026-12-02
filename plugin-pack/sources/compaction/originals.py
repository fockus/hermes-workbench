"""What the engine keeps aside so stock's rewrites cannot erase what the summary needs.

- Tool bodies. Stock replaces old tool bodies with one-line stubs, both in its proactive prune
  (before compaction is due) and inside a compaction, before the summarizer and the deterministic
  sections see them. A failed result's error tail (REQ-011) and a spilled result's path (REQ-010)
  would be lost, so the engine remembers those bodies, keyed by tool-call id, and puts them back
  into the turns it summarizes. Only failed or spilled bodies are kept: spilled ones are
  1500-character previews, inline failures are at most the 4000-character spill threshold.
- Tool calls of summary carriers. When stock folds a summary into the first tail row and that row is
  an assistant tool-call row, the next compaction strips the row from its window, tool calls and all,
  leaving the result without its call. The engine remembers those calls and puts each back in front
  of its result, so the Tool Journal and File Index still see them (REQ-008, REQ-010).

Both belong to one session lineage: they are cleared on a reset, a session end or the start of another
session, and dropped on first use after a rebind to another session (``_scoped``); a compaction's own
session rotation keeps them (``adopt``).
"""
from typing import Any

from agent.context_compressor import ContextCompressor, _content_text_for_contains

from . import errortail

ATTR = "_cq_originals"
CALLS_ATTR = "_cq_carried_calls"
OWNER_ATTR = "_cq_originals_session"  # the session the kept bodies belong to


def _scoped(engine: Any) -> None:
    """Forget what another session left: the engine was rebound since the bodies were kept."""
    session = getattr(engine, "_session_id", "") or ""
    if engine.__dict__.get(OWNER_ATTR, session) != session:
        clear(engine)
    engine.__dict__[OWNER_ATTR] = session


def adopt(engine: Any) -> None:
    """The engine's new session continues the lineage: the kept bodies are now its own."""
    engine.__dict__[OWNER_ATTR] = getattr(engine, "_session_id", "") or ""


def _worth_keeping(content: Any) -> bool:
    text = _content_text_for_contains(content)
    return bool(text) and (errortail.failed(text) or errortail.SPILL_PATH.search(text) is not None)


def remember(engine: Any, messages: list[dict[str, Any]]) -> None:
    """Keep the failed or spilled tool bodies and the summary carriers' tool calls of ``messages``;
    a stub never replaces a kept body."""
    _scoped(engine)
    kept = engine.__dict__.setdefault(ATTR, {})
    calls = engine.__dict__.setdefault(CALLS_ATTR, {})
    for m in messages:
        if m.get("role") == "tool" and m.get("tool_call_id") and _worth_keeping(m.get("content")):
            kept[m["tool_call_id"]] = m.get("content")
        elif m.get("role") == "assistant" and ContextCompressor._is_context_summary_message(m):
            calls.update((tc["id"], tc) for tc in m.get("tool_calls") or [] if isinstance(tc, dict) and tc.get("id"))


def restore(engine: Any, turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``turns`` with every kept tool body put back and a carried call put before a result that lost it."""
    _scoped(engine)
    kept = engine.__dict__.get(ATTR) or {}
    carried = engine.__dict__.get(CALLS_ATTR) or {}
    called = {tc.get("id") for m in turns if m.get("role") == "assistant" for tc in m.get("tool_calls") or []}
    out = []
    for m in turns:
        call_id = m.get("tool_call_id") if m.get("role") == "tool" else None
        if call_id in carried and call_id not in called:
            out.append({"role": "assistant", "content": "", "tool_calls": [carried[call_id]]})
        out.append({**m, "content": kept[call_id]} if call_id in kept else m)
    return out


def clear(engine: Any) -> None:
    """Forget every kept body and call: the engine left the session lineage they belong to."""
    for attr in (ATTR, CALLS_ATTR, OWNER_ATTR):
        engine.__dict__.pop(attr, None)


def forget_compacted(engine: Any, messages: list[dict[str, Any]]) -> None:
    """Drop kept bodies and calls whose results are no longer in ``messages`` (compacted into a summary)."""
    _scoped(engine)
    live = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    for store in (engine.__dict__.get(ATTR) or {}, engine.__dict__.get(CALLS_ATTR) or {}):
        for call_id in [c for c in store if c not in live]:
            del store[call_id]
