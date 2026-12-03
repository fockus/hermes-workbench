"""The deterministic sections carried across repeated compactions (REQ-012, REQ-014).

Each compaction builds the File Index, Tool Journal and User Messages from the turns it compacts.
The turns of earlier compactions are gone by then, so their entries are read back from the previous
summary's own sections and merged in, the newer entry winning:

- File Index: one entry per path; operations accumulate, the final state and turn come from the newest.
- Tool Journal: per-tool counts add up; the newest ``JOURNAL_DETAIL`` entries stay in detail.
- User Messages: earlier verbatim messages (quoted line by line, so a pasted ``## `` line stays inside
  its message) and quotes come first; a message repeated in the new turns
  keeps only its newest copy; the 40000-character budget applies to the merged list.

The previous summary is the engine's ``_previous_summary``: after a restart Hermes rebuilds it from the
handoff rows, possibly several joined, so the last copy of each section is the newest.
"""
from __future__ import annotations

import re
from typing import Optional

from . import quoting, sections, shrink

FILE_INDEX, TOOL_JOURNAL, USER_MESSAGES = "## File Index", "## Tool Journal", "## User Messages"
FILE_LINE = re.compile(r"^- (.+) — ([a-z, ]+); (exists|deleted|unknown); last touch turn (\d+)$")
_NOT_QUOTED = re.compile(r"^\((\d+) earliest not quoted\)$")
_MESSAGE_MARK = re.compile(r"^\[user message \d+\]$")


def previous_body(previous: Optional[str], heading: str) -> str:
    """The body of the last section of ``previous`` whose heading line is exactly ``heading``; '' if none."""
    found = ""
    for piece in shrink.split_sections(previous or ""):
        head, _, body = piece.partition("\n")
        if head.rstrip() == heading:
            found = body
    return found.strip("\n")


def entry_path(match: re.Match) -> str:
    """The path of a parsed File Index line, its escaped carrier delimiters restored."""
    return quoting.unescape(match.group(1))


def file_index(previous: Optional[str], entries: list[sections.FileEntry]) -> str:
    """The rendered File Index: the previous summary's entries merged with ``entries`` by path."""
    merged: dict[str, sections.FileEntry] = {}
    unparsed = []
    for line in previous_body(previous, FILE_INDEX).splitlines():
        match = FILE_LINE.match(line)
        if match:
            path, (_, ops, state, turn) = entry_path(match), match.groups()
            merged[path] = sections.FileEntry(path, tuple(ops.split(", ")), state, int(turn))
        elif line.strip():
            unparsed.append(line)  # kept as written: a never-drop line this parser does not know
    for entry in entries:
        old = merged.get(entry.path)
        if old is not None:
            ops = old.ops + tuple(op for op in entry.ops if op not in old.ops)
            entry = sections.FileEntry(entry.path, ops, entry.final_state, entry.last_touch_turn)
        merged[entry.path] = entry
    rendered = sections.render_file_index(list(merged.values()))
    if unparsed:
        rendered = (rendered or FILE_INDEX) + "\n" + "\n".join(unparsed)
    return rendered


def tool_journal(previous: Optional[str], detailed: list[sections.ToolCallEntry], counts: dict[str, int]) -> str:
    """The rendered Tool Journal: counts added up, the newest ``JOURNAL_DETAIL`` entries in detail.

    An entry naming a spill file is one call; if the previous summary already holds it, the newer copy stays."""
    current = sections.render_tool_journal(detailed, counts).partition("\n")[2]
    lines = previous_body(previous, TOOL_JOURNAL).splitlines() + current.splitlines()
    seen, kept = set(), []
    for line in reversed(lines):
        if line.startswith("- ") and " — full output: " in line:
            if line in seen:
                continue
            seen.add(line)
        kept.append(line)
    if not any(line.strip() for line in kept):
        return ""
    return shrink.journal_to_counts(TOOL_JOURNAL + "\n" + "\n".join(reversed(kept)) + "\n").rstrip("\n")


def earlier_users(previous: Optional[str]) -> sections.EarlierUsers:
    """The user messages of the previous summary's own section: unquoted count, quotes and verbatim texts.

    Read line by line: the header lines up to the exact verbatim line, then ``[user message N]`` marks,
    each followed by its message's quoted lines. Quoting writes an empty line of a message as ``>``, so only
    unquoted empty lines at a message's end (the section's own separators) are dropped."""
    body = previous_body(previous, USER_MESSAGES)
    if not body:
        return sections.EarlierUsers()
    unquoted, quotes, texts, verbatim = 0, [], [], False
    for line in body.split("\n"):
        if not verbatim:
            match = _NOT_QUOTED.match(line)
            if match:
                unquoted = int(match.group(1))
            elif line.startswith("> "):
                quotes.append(line[2:])
            verbatim = line == sections.VERBATIM_LINE
        elif _MESSAGE_MARK.match(line):
            texts.append([])
        elif texts:
            texts[-1].append(line)
    for lines in texts:
        while lines and lines[-1] == "":
            lines.pop()
    return sections.EarlierUsers(unquoted, tuple(quotes), tuple(
        "\n".join(sections.unquote_line(line) for line in lines) for lines in texts))
