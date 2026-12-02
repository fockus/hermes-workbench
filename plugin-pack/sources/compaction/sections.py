"""Deterministic summary sections built from the message history, no model involved (design C2, C3).

- ``build_file_index`` / ``render_file_index``: every path touched by a successful file tool call
  (read_file, write_file, patch incl. V4A, terminal rm/mv/cp/touch) with its operations, final
  state and the assistant turn that last touched it (REQ-008). Failure is judged by
  ``errortail.failed``, so a spilled result counts by its spill file.
- ``build_tool_journal`` / ``render_tool_journal``: the last 20 tool calls in detail (short args,
  status, spill path) and older calls as per-tool counts (REQ-010).
- ``render_user_messages``: real user rows verbatim (every line quoted with ``> ``), newest first
  within 40000 characters, older ones as short quotes with a ``session_search`` pointer (REQ-012); earlier compactions' messages
  come in as ``EarlierUsers``. A /steer row counts with its
  inner text: stock marks it synthetic, but it holds the user's own words.
- ``is_synthetic``: user-role rows that are runtime scaffolding, by the stock rules plus the
  delegation and keep-going notices (REQ-016).
"""
from __future__ import annotations

import json
import re
import shlex
from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal, Optional

from agent.context_compressor import _content_text_for_contains, _synthetic_user_row, _typed_user_text
from agent.conversation_compression import (
    _STEER_FALLBACK_OPEN,
    _extract_steer_text_from_message,
    _is_real_user_message,
)

from .errortail import SPILL_PATH, failed
from .quoting import cut as _cut_to
from .quoting import escape as _escape
from .quoting import rendered as _rendered
from .quoting import quote_lines, unquote_line  # noqa: F401 -- part of this module's interface (carry, eval)
from .spill import redact, redact_fields

JOURNAL_DETAIL = 20
ARGS_BRIEF_CHARS = 120
USER_MESSAGES_BUDGET = 40_000
QUOTE_CHARS = 160
QUOTE_LIMIT = 30
MIN_CUT_CHARS = 2_000  # less budget than this left: an oversized message is quoted, not cut
VERBATIM_LINE = "Verbatim, oldest first:"
EXTRA_SYNTHETIC_PREFIXES = ("[keep-going]", "[ASYNC DELEGATION")  # keep-going/__init__.py PREFIX

Op = Literal["read", "edited", "created", "deleted"]


@dataclass(frozen=True)
class FileEntry:
    path: str
    ops: tuple[Op, ...]
    final_state: Literal["exists", "deleted", "unknown"]
    last_touch_turn: int


@dataclass(frozen=True)
class ToolCallEntry:
    tool: str
    args_brief: str  # ≤ ARGS_BRIEF_CHARS
    status: Literal["ok", "error"]
    spill_path: Optional[str]


@dataclass(frozen=True)
class _Call:
    turn: int
    tool: str
    args: dict
    result: Optional[str]  # None: the call never got a result


def is_synthetic(message: Any) -> bool:
    """A user-role row the runtime wrote (notices, nudges, summaries) rather than the person."""
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    text = _typed_user_text(_content_text_for_contains(message.get("content"))).strip()
    return (not _is_real_user_message(message) or _synthetic_user_row(text)
            or text.startswith(EXTRA_SYNTHETIC_PREFIXES))


def _calls(messages: list[dict[str, Any]]) -> list[_Call]:
    """Tool calls in order, each with its turn (1-based assistant message ordinal) and result text."""
    results = {m.get("tool_call_id"): _content_text_for_contains(m.get("content"))
               for m in messages if m.get("role") == "tool"}
    out, turn = [], 0
    for message in messages:
        if message.get("role") != "assistant":
            continue
        turn += 1
        for tc in message.get("tool_calls") or []:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (TypeError, ValueError):
                args = {}
            out.append(_Call(turn, str(fn.get("name") or "?"), args if isinstance(args, dict) else {},
                             results.get(tc.get("id"))))
    return out


_V4A = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+?)\s*$", re.M)
_V4A_OPS = {"Add": "created", "Update": "edited", "Delete": "deleted"}
_SEPARATORS = {"&&", "||", ";", "|", "&"}
_REDIRECTS = {">", ">>", "<", ">&", "&>", "<<", ">|"}


def _terminal_ops(command: str) -> list[tuple[str, str]]:
    """``(path, op)`` for rm/unlink/mv/cp/touch in a shell command; anything unparsable is skipped."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    ops, segment = [], []
    for token in tokens + [";"]:
        if token not in _SEPARATORS:
            segment.append(token)
            continue
        cut = next((i for i, t in enumerate(segment) if t in _REDIRECTS), len(segment))
        if 0 < cut < len(segment) and segment[cut - 1].isdigit():
            cut -= 1  # the fd of a redirection such as 2>/dev/null
        words = segment[:cut]
        segment = []
        if not words:
            continue
        name = words[0].rsplit("/", 1)[-1]
        paths = [w for w in words[1:] if not w.startswith("-") and not any(c in w for c in "*?$`")]
        if name in ("rm", "unlink"):
            ops += [(p, "deleted") for p in paths]
        elif name == "touch":
            ops += [(p, "created") for p in paths]
        elif name == "mv" and len(paths) >= 2:
            ops += [(p, "deleted") for p in paths[:-1]] + [(paths[-1], "created")]
        elif name == "cp" and len(paths) >= 2:
            ops.append((paths[-1], "created"))
    return ops


def _file_ops(call: _Call, known: dict) -> list[tuple[str, str]]:
    path = call.args.get("path")
    path = path if isinstance(path, str) and path else None
    if call.tool == "read_file" and path:
        return [(path, "read")]
    if call.tool == "write_file" and path:
        alive = path in known and known[path]["state"] != "deleted"
        return [(path, "edited" if alive else "created")]
    if call.tool == "patch":
        patch = call.args.get("patch")
        if call.args.get("mode") == "patch" and isinstance(patch, str):
            return [(p, _V4A_OPS[kind]) for kind, p in _V4A.findall(patch)]
        return [(path, "edited")] if path else []
    if call.tool == "terminal" and isinstance(call.args.get("command"), str):
        return _terminal_ops(call.args["command"])
    return []


def build_file_index(messages: list[dict[str, Any]]) -> list[FileEntry]:
    """One entry per path touched by a successful file operation, in order of first touch."""
    known: dict[str, dict] = {}
    for call in _calls(messages):
        ops = _file_ops(call, known)
        if not ops or failed(call.result):
            continue
        for path, op in ops:
            entry = known.setdefault(path, {"ops": [], "state": "exists", "turn": 0})
            if op not in entry["ops"]:
                entry["ops"].append(op)
            entry["state"] = "deleted" if op == "deleted" else "exists"
            entry["turn"] = call.turn
    return [FileEntry(path, tuple(e["ops"]), e["state"], e["turn"]) for path, e in known.items()]


def render_file_index(entries: list[FileEntry]) -> str:
    if not entries:
        return ""
    lines = ["- %s — %s; %s; last touch turn %d" % (_escape(e.path), ", ".join(e.ops), e.final_state, e.last_touch_turn)
             for e in entries]
    return "## File Index\n" + "\n".join(lines)


def _args_brief(args: dict) -> str:
    """``key=value`` pairs, decoded values redacted with their keys first (``spill.redact_fields``), each pair
    redacted whole with its key (a credential known only by its field name), then shortened; the brief gets
    a final pass, and Hermes's carrier delimiters are escaped (it lands in the Tool Journal and Current Work)."""
    parts = []
    for key, value in redact_fields(args).items():
        text = " ".join(redact("%s=%s" % (key, value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False))).split())
        parts.append(text if len(text) <= 60 + len(str(key)) + 1 else text[:60 + len(str(key))] + "…")
    brief = ", ".join(parts)
    return _escape(redact(brief if len(brief) <= ARGS_BRIEF_CHARS else brief[:ARGS_BRIEF_CHARS - 1] + "…"))


def build_tool_journal(messages: list[dict[str, Any]]) -> tuple[list[ToolCallEntry], dict[str, int]]:
    """The last ``JOURNAL_DETAIL`` calls in detail and ``{tool: count}`` for the older ones."""
    calls = _calls(messages)
    older, recent = calls[:-JOURNAL_DETAIL], calls[-JOURNAL_DETAIL:]
    detailed = []
    for call in recent:
        match = SPILL_PATH.search(call.result or "")
        detailed.append(ToolCallEntry(call.tool, _args_brief(call.args), "error" if failed(call.result) else "ok",
                                      match.group(1) if match else None))
    return detailed, dict(Counter(call.tool for call in older))


def counts_line(counts: dict[str, int]) -> str:
    return "Older calls (counts): " + ", ".join("%s ×%d" % kv for kv in sorted(counts.items()))


def render_tool_journal(detailed: list[ToolCallEntry], counts: dict[str, int]) -> str:
    if not detailed and not counts:
        return ""
    lines = ["## Tool Journal"]
    if counts:
        lines.append(counts_line(counts))
    for e in detailed:
        lines.append("- %s(%s) %s%s" % (e.tool, e.args_brief, e.status,
                                        " — full output: %s" % e.spill_path if e.spill_path else ""))
    return "\n".join(lines)


@dataclass(frozen=True)
class EarlierUsers:
    """User messages of earlier compactions, read back from the previous summary (``carry.earlier_users``)."""
    unquoted: int = 0
    quotes: tuple[str, ...] = ()  # already shortened, oldest first
    texts: tuple[str, ...] = ()  # verbatim, oldest first


def _quote(text: str) -> str:
    flat = " ".join(text.split())
    return _escape(flat if len(flat) <= QUOTE_CHARS else flat[:QUOTE_CHARS] + " …")


def _pointer(session_id: str) -> str:
    return "session_search(query='<keywords>'%s)" % (", session_id='%s'" % session_id if session_id else "")


def user_words(message: dict[str, Any]) -> Optional[str]:
    """The person's words in a row: a /steer row's inner text, a real user row's text (verbatim), else None."""
    if message.get("role") != "user":
        return None
    text = _typed_user_text(_content_text_for_contains(message.get("content")))
    if text.lstrip().startswith(_STEER_FALLBACK_OPEN):
        return _extract_steer_text_from_message(message)
    return None if is_synthetic(message) else text


def render_user_messages(messages: list[dict[str, Any]], session_id: str,
                         carried: EarlierUsers = EarlierUsers(), budget: int = USER_MESSAGES_BUDGET) -> str:
    """Real user messages after ``carried`` ones: newest first whole while their rendered form (quoting
    included) fits ``budget`` characters, older ones as quotes. A carried message repeated in ``messages``
    keeps only its newest copy."""
    new = [redact(t) for t in map(user_words, messages) if t is not None]  # whole, before quoting or cutting
    texts = [t for t in carried.texts if t not in new] + new
    whole, used, cut = 0, 0, None
    for text in reversed(texts):
        if used + _rendered(text) > budget:
            if budget - used >= MIN_CUT_CHARS:  # the rest of the budget goes to this message
                cut, whole = _cut_to(text, budget - used, _pointer(session_id)), whole + 1
            break
        used += _rendered(text)
        whole += 1
    quotes = list(carried.quotes) + [_quote(t) for t in texts[:len(texts) - whole]]
    if not texts and not quotes and not carried.unquoted:
        return ""
    unquoted = carried.unquoted + max(0, len(quotes) - QUOTE_LIMIT)
    quotes = quotes[-QUOTE_LIMIT:]
    lines = ["## User Messages"]
    if quotes or unquoted:
        lines.append("%d older message(s), quoted; full text via %s:" % (unquoted + len(quotes), _pointer(session_id)))
        if unquoted:
            lines.append("(%d earliest not quoted)" % unquoted)
        lines += ["> " + quote for quote in quotes]
    lines.append(VERBATIM_LINE)
    for n, text in enumerate(texts[len(texts) - whole:], unquoted + len(quotes) + 1):
        if cut is not None:
            text, cut = cut, None  # the oldest verbatim message is the one cut to the budget
        lines.append("[user message %d]\n%s" % (n, quote_lines(text)))
    return "\n".join(lines)
