"""Quoting of verbatim user text in the summary, reversible exactly (Astra review round 1).

- ``quote_lines(text)``: every line quoted with ``> `` as stock's lean user section does, so a pasted
  ``## `` line never reads as a summary heading, and Hermes's carrier delimiters escaped.
- ``unquote_line(line)``: one quoted line back, exactly; ``unescape(line)`` an escaped field back.
- ``rendered(text)`` / ``cut(text, room, pointer)``: the characters a message takes in the section, and the
  largest head (three quarters) and end of an oversized message whose rendered form fits ``room``, with a
  note naming both lengths and the ``pointer`` to the whole text (rendering grows with what is kept).
- ``escape(line)``: stock looks for its end marker and merged-summary delimiter anywhere in a summary and
  cuts the summary there, so quoted text holds them with a word joiner after their first character; a
  word joiner of the text itself is doubled, which makes the escape reversible.
"""
from __future__ import annotations

import re

from agent.context_compressor import _MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER

_JOINER = "\u2060"
_DELIMITERS = (_SUMMARY_END_MARKER, _MERGED_SUMMARY_DELIMITER)
_UNESCAPE = re.compile(_JOINER + "(" + _JOINER + "?)")


def escape(line: str) -> str:
    line = line.replace(_JOINER, _JOINER * 2)
    for delimiter in _DELIMITERS:
        line = line.replace(delimiter, delimiter[0] + _JOINER + delimiter[1:])
    return line


def unescape(line: str) -> str:
    return _UNESCAPE.sub(lambda m: m.group(1), line)


def quote_lines(text: str) -> str:
    return "\n".join("> " + escape(line) if line else ">" for line in text.split("\n"))


def unquote_line(line: str) -> str:
    """An unquoted line (a summary written before quoting) stays as is."""
    if line == ">":
        return ""
    return unescape(line[2:]) if line.startswith("> ") else line


HEADER_CHARS = len("\n[user message 1000]\n")


def rendered(text: str) -> int:
    """Characters ``text`` takes in the section: quoted, escaped, with its ``[user message n]`` line."""
    return len(quote_lines(text)) + HEADER_CHARS


def cut(text: str, room: int, pointer: str) -> str:
    note = "[message cut to its first %%d and last %%d of %d characters; full text via %s]" % (len(text), pointer)

    def kept(keep: int) -> str:
        head, end = text[:keep * 3 // 4], text[len(text) - keep // 4:] if keep // 4 else ""
        return "%s\n%s\n%s" % (head, note % (len(head), len(end)), end)

    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        low, high = (mid, high) if rendered(kept(mid)) <= room else (low, mid - 1)
    return kept(low)
