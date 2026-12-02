"""Never-drop accounting of the release gate (REQ-018; Astra review round 2: exact or failed).

``never_drop_kept(runs)`` reads each compaction's handoff strictly between stock's carrier boundaries
(``handoff``: exactly one summary row in exactly one of stock's layouts, checked on the raw row before it
is projected: the summary leading with the live request after its end marker, or the old tail row, one
merge delimiter and the summary last; anything else is ambiguous) and counts a never-drop section as kept
only when an exact check proves it:

- File Index: every path a compacted call touched is the path of a parsed entry line (not a substring of
  another path, not prose).
- User Messages: every compacted user message (a source occurrence no live user row answers for: the rows
  ahead of the handoff match the start, those after it the end, in order, each once) is there whole, in the
  exact cut ``quoting.cut`` writes with this session's pointer, or as its exact older-message quote, each
  kept block or quote answering for one occurrence. Only the earliest may be absent, as many as the engine's
  own rendering of those requests omits; neither the summary's count nor what it kept sets that number.
- Goal, Constraints & Preferences, Key Decisions, Current Work, Next Step: model prose. What is exact about
  them is that the section is present and written (not empty, not the template the summarizer was given);
  their content is graded against the full session by the judged probe categories, not here.

Anything it cannot read exactly (no carrier, two carriers, a missing end marker) fails every section.
"""
from __future__ import annotations

from typing import Optional

from agent.context_compressor import (
    _MERGED_SUMMARY_DELIMITER,
    _INFLIGHT_TASK_REPLAY_HEADER,
    _SUMMARY_END_MARKER,
    ContextCompressor,
    _content_text_for_contains,
)
from session_rules.turns import _handoff_only_content

from compaction.plugin import carry, quoting, resume, sections, shrink, spill

NEVER_DROP = ("## Goal", "## Constraints & Preferences", "## Key Decisions", "## Current Work", "## Next Step",
              "## File Index", "## User Messages")


def handoff(after: list[dict]) -> Optional[str]:
    """The summary body of the one handoff row of ``after``; None unless it is exactly readable."""
    rows = [m for m in after if ContextCompressor._is_context_summary_message(m)]
    if len(rows) != 1:
        return None
    raw = _content_text_for_contains(rows[0].get("content")).strip()
    leads = ContextCompressor._starts_with_summary_prefix(raw)
    if leads and _MERGED_SUMMARY_DELIMITER not in raw:  # the live request follows the first end marker
        carrier = raw.partition(_SUMMARY_END_MARKER)[0]
    elif not leads and raw.count(_MERGED_SUMMARY_DELIMITER) == 1:  # nothing follows the summary's end marker
        carrier = raw.partition(_MERGED_SUMMARY_DELIMITER)[2].strip()
        if carrier.count(_SUMMARY_END_MARKER) != 1 or not carrier.endswith(_SUMMARY_END_MARKER):
            return None
        carrier = carrier[:-len(_SUMMARY_END_MARKER)]
    else:
        return None
    text = _content_text_for_contains(_handoff_only_content(rows[0].get("content"))).strip()
    if _SUMMARY_END_MARKER not in raw or text.partition(_SUMMARY_END_MARKER)[0].strip() != carrier.strip() \
            or not ContextCompressor._starts_with_summary_prefix(carrier):
        return None  # stock projects another part of the row than its layout names
    return ContextCompressor._strip_summary_prefix(carrier)


def _bodies(summary: str) -> dict[str, str]:
    """``{heading line: body}`` of each ``## `` section (the first one of a heading)."""
    out: dict[str, str] = {}
    for piece in shrink.split_sections(summary):
        heading, _, body = piece.partition("\n")
        if heading.startswith("## "):
            out.setdefault(heading.strip(), body)
    return out


def _call_ids(message: dict) -> set:
    if message.get("role") == "tool":
        return {message.get("tool_call_id")}
    return {c.get("id") for c in message.get("tool_calls") or []}


def _entry_paths(body: str) -> set[str]:
    return {carry.entry_path(m) for m in map(carry.FILE_LINE.match, body.splitlines()) if m}


def _cut_form(text: str, kept: str, pointer: str) -> bool:
    """``kept`` is exactly what the engine writes for ``text`` cut to a room of at least ``MIN_CUT_CHARS``
    (any smaller room quotes the message instead), with this session's ``pointer``."""
    room = max(quoting.rendered(kept), sections.MIN_CUT_CHARS)
    return kept != text and quoting.cut(text, room, pointer) == kept


def _users_kept(texts: list[str], summary: str, session_id: str) -> bool:
    """Every compacted request answered by its own verbatim block, exact cut or quote (each used once, newest
    first as the engine fills the section); only the earliest may be absent, as many as the engine's own
    rendering of these requests omits (never what the candidate kept)."""
    earlier, pointer = carry.earlier_users(summary), sections._pointer(session_id)
    blocks, quotes = list(earlier.texts), list(earlier.quotes)
    allowed = carry.earlier_users(sections.render_user_messages(
        [{"role": "user", "content": t} for t in texts], session_id)).unquoted

    def take(pool: list, match) -> bool:
        i = next((k for k, item in enumerate(pool) if match(item)), None)
        return i is not None and pool.pop(i) is not None

    missing = [t for t in reversed(texts) if not take(blocks, lambda b: b == t or _cut_form(t, b, pointer))
               and not take(quotes, lambda q: q == sections._quote(t))][::-1]
    return len(missing) <= allowed and missing == texts[:len(missing)]


def _compacted_users(before: list[dict], after: list[dict]) -> list[str]:
    """The person's words in ``before`` that ``after`` does not hold live: the user rows ahead of the handoff are
    matched to the start of ``before`` and those after it to the end, in order, each once; a replayed
    in-flight task stands for its latest occurrence."""
    words = [(i, t.strip()) for i, t in enumerate(map(sections.user_words, before)) if t and t.strip()]
    at = next((k for k, m in enumerate(after) if ContextCompressor._is_context_summary_message(m)), len(after))
    rows = [m for m in map(ContextCompressor._strip_context_summary_handoff_message, after)]
    raw = [_content_text_for_contains(m.get("content")).strip() if m and m.get("role") == "user" else "" for m in rows]
    replays = [t[len(_INFLIGHT_TASK_REPLAY_HEADER):].strip() for t in raw[at:] if t.startswith(_INFLIGHT_TASK_REPLAY_HEADER)]
    live_words = [[t.strip() for k, m in span if m and not raw[k].startswith(_INFLIGHT_TASK_REPLAY_HEADER)
                   and (t := sections.user_words(m)) and t.strip()]
                  for span in (list(enumerate(rows))[:at], list(enumerate(rows))[at:])]
    live: set = set()
    for side, seq in ((words, live_words[0]), (words[::-1], live_words[1][::-1])):
        for (i, t), want in zip(side, seq):
            if t != want or i in live:
                break
            live.add(i)
    for text in replays:
        i = next((i for i, t in reversed(words) if t == text and i not in live), None)
        live |= {i} if i is not None else set()
    return [spill.redact(t) for i, t in words if i not in live]


def _checks(before: list[dict], after: list[dict]) -> dict:
    """``{heading: summary -> kept}`` for the never-drop sections a summary of ``before`` must hold."""
    kept_ids = set().union(*(_call_ids(m) for m in after))
    calls = [m for m in before if _call_ids(m) and not _call_ids(m) & kept_ids]
    texts = _compacted_users(before, after)
    paths = [e.path for e in sections.build_file_index(calls)]

    def written(heading):
        return lambda summary: heading in _bodies(summary) and resume.written(_bodies(summary)[heading])

    checks = {h: written(h) for h in NEVER_DROP if h not in ("## File Index", "## User Messages")}
    if paths:
        checks["## File Index"] = lambda summary: set(paths) <= _entry_paths(_bodies(summary).get("## File Index", ""))
    if texts:
        session_id = getattr(before, "session_id", "")
        checks["## User Messages"] = lambda summary: ("## User Messages" in _bodies(summary)
                                                      and _users_kept(texts, summary, session_id))
    return checks


def never_drop_kept(runs: list[tuple[list[dict], list[dict]]]) -> float:
    """Share of the required never-drop sections each ``(before, after)`` compaction provably kept."""
    kept = required = 0
    for before, after in runs:
        summary, checks = handoff(after), _checks(before, after)
        required += len(checks)
        kept += 0 if summary is None else sum(1 for ok in checks.values() if ok(summary))
    return kept / required if required else 1.0
