"""Failure verdicts and error tails of tool outputs (design C2, REQ-010, REQ-011).

- ``failed(result)``: whether a tool result reports failure.
- ``error_tail(result)``: the last 40 lines of each output field of a failed tool result, each line
  capped at ``LINE_CHARS`` and the tail at ``TAIL_CHARS`` (its newest lines kept).
- ``tails_block(tails)``: the tails the summary prompt gets, newest first within ``BLOCK_CHARS``, so the
  block adds a bounded amount to stock's bounded summary input (REQ-001, REQ-011).

A spilled result is judged by the status spill captured from its whole output (the preview holds only
the head, and Hermes terminal results put ``exit_code`` after ``output``), and its tail is the one spill
stored beside the file, read only for the session and call that spilled it (``spill.tail_for``).
"""
from __future__ import annotations

import json
import re
from typing import Optional

from . import spill

TAIL_LINES = 40
LINE_CHARS = 1_000
TAIL_CHARS = 8_000
BLOCK_CHARS = 24_000
SPILL_PATH = re.compile(r"Full output: (/\S+\.txt)\s*$")  # the line spill.transform_tool_result appends
_STATUS = re.compile(r"; status: (failed|ok)\](?: Full output: \S+)?\s*$")  # captured at spill time
_ERROR_HEAD = re.compile(r'"error"\s*:\s*"[^"]|"success"\s*:\s*false|"exit_code"\s*:\s*-?[1-9]')


def says_failed(text: str) -> bool:
    """True when a tool output reports failure; a truncated JSON output is judged by what it shows."""
    text = text.strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text.startswith("{") and bool(_ERROR_HEAD.search(text[:2000]))
    if not isinstance(data, dict):
        return False
    code = data.get("exit_code")
    return bool(data.get("error")) or data.get("success") is False or (
        isinstance(code, int) and not isinstance(code, bool) and code != 0)


def failed(result: Optional[str]) -> bool:
    """True when a tool result reports failure (None: the call never got one); a spilled result by the
    status spill captured from its whole output."""
    if result is None:
        return True
    status = _STATUS.search(result)
    return status.group(1) == "failed" if status else says_failed(result)


def _capped_line(line: str) -> str:
    if len(line) <= LINE_CHARS:
        return line
    half = LINE_CHARS // 2
    return "%s …[%d chars cut]… %s" % (line[:half], len(line) - 2 * half, line[-half:])


def _last_lines(text: str) -> str:
    """The last ``TAIL_LINES`` lines, each capped; the oldest of them go while over ``TAIL_CHARS``."""
    lines = [_capped_line(line) for line in text.rstrip("\n").splitlines()[-TAIL_LINES:]]
    cut = 0
    while cut < len(lines) - 1 and sum(len(line) + 1 for line in lines[cut:]) > TAIL_CHARS:
        cut += 1
    return "\n".join((["…[%d earlier line(s) cut]" % cut] if cut else []) + lines[cut:])


def tail_lines(text: str) -> str:
    """The last ``TAIL_LINES`` lines of each output field of a whole tool output, each field redacted
    whole before any line is capped or cut (a cut secret keeps its middle)."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    fields = ([(k, spill.redact(v)) for k, v in data.items() if isinstance(v, str) and v.strip()]
              if isinstance(data, dict) else [("output", spill.redact(text))])
    tail = "\n".join("%s:\n%s" % (name, _last_lines(value)) for name, value in fields)
    if len(tail) > TAIL_CHARS + 1_000:  # several long fields: the first fields stay
        tail = tail[:TAIL_CHARS + 1_000] + "\n…[later fields cut]"
    return tail


def error_tail(result: Optional[str], session_id: Optional[str] = "", call_id: Optional[str] = "") -> str:
    """The last ``TAIL_LINES`` lines of each output field of a failed tool result; '' if it did not fail.
    A spilled result's tail is the one spill captured for this session's call (``spill.tail_for``)."""
    if result is None or not failed(result):
        return ""
    match = SPILL_PATH.search(result)
    if match and _STATUS.search(result):
        body = spill.tail_for(match.group(1), session_id=session_id, call_id=call_id)
        path = "; full output: %s" % match.group(1)
    else:
        body, path = tail_lines(result), ""
    return "[failed tool output — last %d lines%s]\n%s" % (TAIL_LINES, path, body) if body else ""


_LEFT_OUT = "[%d older failed output(s) left out to bound the prompt; the Tool Journal and spill files hold them]"


def tails_block(tails: list[str]) -> str:
    """``tails`` (oldest first) newest first within ``BLOCK_CHARS``, in order, with a note when some are left out."""
    kept, used = [], len(_LEFT_OUT % len(tails)) + 2  # room for the note, which counts toward the bound
    for tail in reversed(tails):
        if used + len(tail) + 2 > BLOCK_CHARS:
            break
        kept.insert(0, tail)
        used += len(tail) + 2
    left_out = len(tails) - len(kept)
    note = [_LEFT_OUT % left_out] if left_out else []
    return "\n\n".join(note + kept)
