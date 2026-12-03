"""Current Work and Next Step for every summary that replaces history (Astra review round 1).

``ensure(summary, turns)``: when the summarizer left either section out or kept the template's bracketed
instruction, it is derived from the compacted turns (the last tool call and assistant note; the latest
user request) and marked as derived. Written sections stay as the model wrote them. Rejecting such a
summary instead would break the frozen REQ-005 check, whose flash summary holds only a Goal.
"""
from __future__ import annotations

import re
from typing import Any

from . import sections, shrink
from .quoting import escape
from .spill import redact

HEADINGS = ("## Current Work", "## Next Step")
QUOTE_CHARS = 300
_UNFILLED = re.compile(r"\[[^\]]*\]")
_DERIVED = "(derived from the compacted turns; the summary did not state it)"
AUTO_NOTE = "(File Index, Tool Journal and User Messages are added after your summary automatically; do not write them.)"
# The template the summarizer is given for both sections (REQ-007), before Critical Context.
CURRENT_WORK_NEXT_STEP = """

## Current Work
[What was being worked on when the turns above end: the task, the file, function or command in hand, and how far it got.]

## Next Step
[The exact next action, so the agent can resume without re-reading anything: the file and location, the command or tool call, and what to check first. Name the precise place to resume, not a general direction.]
%s""" % AUTO_NOTE


def written(body: str) -> bool:
    """A section with content of its own: not empty, not the template's bracketed instruction, not the
    template's own note about the sections added after it (an unchanged copy of the emitted template)."""
    return bool(_UNFILLED.sub("", body.replace(AUTO_NOTE, "")).strip())


def _quote(text: str) -> str:
    """Redacted whole, then shortened; Hermes's carrier delimiters escaped (``quoting.escape``)."""
    flat = " ".join(redact(text).split())
    return "“%s”" % escape(flat if len(flat) <= QUOTE_CHARS else flat[:QUOTE_CHARS] + " …")


def _work(turns: list[dict[str, Any]]) -> str:
    detailed, _ = sections.build_tool_journal(turns)
    notes = [m.get("content") for m in turns if m.get("role") == "assistant" and isinstance(m.get("content"), str)
             and m.get("content").strip()]
    parts = [_DERIVED]
    if detailed:
        last = detailed[-1]
        parts.append("Last tool call: %s(%s) %s." % (last.tool, last.args_brief, last.status))
    if notes:
        parts.append("Last assistant note: %s." % _quote(notes[-1]))
    return " ".join(parts)


def _step(turns: list[dict[str, Any]]) -> str:
    asks = [t for t in map(sections.user_words, turns) if t and t.strip()]
    where = ("Continue from the latest user request: %s" % _quote(asks[-1]) if asks
             else "Continue from the Historical Task Snapshot")
    return "%s %s; check the File Index and Tool Journal before acting." % (_DERIVED, where)


def ensure(summary: str, turns: list[dict[str, Any]]) -> str:
    pieces = shrink.split_sections(summary)
    bodies = {}
    for piece in pieces:
        heading, _, body = piece.partition("\n")
        bodies.setdefault(heading.strip(), body)
    missing = [h for h in HEADINGS if not written(bodies.get(h, ""))]
    if not missing:
        return summary
    kept = "".join(p for p in pieces if p.partition("\n")[0].strip() not in missing)
    derived = {"## Current Work": _work, "## Next Step": _step}
    return kept.rstrip("\n") + "\n\n" + "\n\n".join("%s\n%s" % (h, derived[h](turns)) for h in missing)
