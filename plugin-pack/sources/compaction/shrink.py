"""Priority shrink of a summary to the token cap (design C4; REQ-014, REQ-015).

A summary is a sequence of ``## `` sections. While it is over the cap, four kinds of section are
reduced, in this order and each only as far as needed:

1. the detailed session log: its oldest lines go first;
2. the working hypotheses: oldest lines first;
3. completed actions: all but the last 30 are rolled into milestone lines;
4. the tool journal: entries before the newest 20 become per-tool counts.

No other section is touched. That includes the never-drop set (goal, constraints, user messages,
key decisions, current work, next step, file index), so none of it can ever be lost: ``shrink_summary``
returns a summary whose untouchable sections alone exceed the cap over the cap. ``fit_summary`` then quotes
older user messages instead of keeping them whole, and when even that does not fit it raises
``OversizedSummary`` so the engine keeps the history unchanged.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Callable

from agent.model_metadata import CHARS_PER_TOKEN, estimate_tokens_rough

from .sections import JOURNAL_DETAIL, counts_line

CAP_TOKENS = 12_000
ACTIONS_DETAIL = 30
MILESTONE_SIZE = 10
BRIEF_CHARS = 80
MIN_STEP_CHARS = 2_000  # each refit lowers the User Messages budget by at least this much

logger = logging.getLogger(__name__)

_HEADING = re.compile(r"^## ", re.M)
_ACTION = re.compile(r"^\s*(\d+)\.\s+(.*)$")
_MILESTONE = re.compile(r"^- Milestone \(actions (\S+)–(\S+)\): (.*)$")
_ENTRY = re.compile(r"^- ([^\s(]+)\(")
_COUNTS = re.compile(r"^Older calls \(counts\): (.*)$")
_COUNT = re.compile(r"(\S+) ×(\d+)")


def split_sections(text: str) -> list[str]:
    """``text`` cut before every ``## `` heading; the first piece is the preamble. Joining restores ``text``."""
    bounds = [0] + [m.start() for m in _HEADING.finditer(text) if m.start()] + [len(text)]
    return [text[a:b] for a, b in zip(bounds, bounds[1:])]


def drop_sections(text: str, prefixes: tuple[str, ...]) -> str:
    """``text`` without the sections whose heading line starts with one of ``prefixes``."""
    return "".join(s for s in split_sections(text) if not s.startswith(prefixes))


def _split(section: str) -> tuple[str, list[str]]:
    heading, _, body = section.partition("\n")
    return heading + "\n", body.splitlines(keepends=True)


def _trim_oldest(section: str, over: int) -> str:
    """Drop body lines from the top until ``over`` tokens are freed; an emptied section goes whole."""
    heading, lines = _split(section)
    target = estimate_tokens_rough(section) - over
    freed, cut = 0, 0
    while cut < len(lines) and freed < over:  # fast cut: per-line estimates round up, so it falls short
        freed += estimate_tokens_rough(lines[cut])
        cut += 1
    while cut < len(lines) and estimate_tokens_rough(heading + "".join(lines[cut:])) > target:
        cut += 1
    return heading + "".join(lines[cut:]) if cut < len(lines) else ""


def _brief(text: str) -> str:
    head = text.split(" — ", 1)[0].strip()
    return head if len(head) <= BRIEF_CHARS else head[:BRIEF_CHARS - 1] + "…"


def _roll_up_actions(section: str, over: int) -> str:
    """Keep the last ``ACTIONS_DETAIL`` numbered actions whole and fold older ones into milestone lines;
    while still over, merge the oldest milestones (carried from earlier summaries too) pairwise."""
    heading, lines = _split(section)
    target = estimate_tokens_rough(section) - over
    lead, milestones, items = [], [], []
    for line in lines:
        if _ACTION.match(line):
            items.append([line])
        elif items:
            items[-1].append(line)
        elif _MILESTONE.match(line):
            milestones.append(line)
        else:
            lead.append(line)
    older, recent = items[:-ACTIONS_DETAIL], items[-ACTIONS_DETAIL:]
    for start in range(0, len(older), MILESTONE_SIZE):
        group = [_ACTION.match(item[0]) for item in older[start:start + MILESTONE_SIZE]]
        milestones.append("- Milestone (actions %s–%s): %s\n" % (
            group[0].group(1), group[-1].group(1), "; ".join(_brief(m.group(2)) for m in group)))

    def joined() -> str:
        return heading + "".join(lead) + "".join(milestones) + "".join(line for item in recent for line in item)

    while len(milestones) > 1 and estimate_tokens_rough(joined()) > target:
        first, second = _MILESTONE.match(milestones[0]), _MILESTONE.match(milestones[1])
        milestones[:2] = ["- Milestone (actions %s–%s): %s\n" % (first.group(1), second.group(2), _brief(first.group(3)))]
    return joined() if older or milestones else section


def journal_to_counts(section: str, over: int = 0) -> str:
    """Keep the newest ``JOURNAL_DETAIL`` entries; older ones and every counts line join one counts line."""
    heading, lines = _split(section)
    entries = [i for i, line in enumerate(lines) if _ENTRY.match(line)]
    count_lines = [i for i, line in enumerate(lines) if _COUNTS.match(line)]
    if len(entries) <= JOURNAL_DETAIL and len(count_lines) <= 1:
        return section
    older = set(entries[:-JOURNAL_DETAIL])
    counts: Counter = Counter()
    rest = []
    for i, line in enumerate(lines):
        found = _COUNTS.match(line)
        if found:
            counts.update({name: int(n) for name, n in _COUNT.findall(found.group(1))})
        elif i in older:
            counts[_ENTRY.match(line).group(1)] += 1
        else:
            rest.append(line)
    return heading + counts_line(dict(counts)) + "\n" + "".join(rest)


STEPS = (
    ("## Detailed Session Log", _trim_oldest),
    ("## Unverified / Working Hypotheses", _trim_oldest),
    ("## Completed Actions", _roll_up_actions),
    ("## Tool Journal", journal_to_counts),
)


def shrink_summary(text: str, cap_tokens: int = CAP_TOKENS) -> str:
    """``text`` reduced in priority order until it fits ``cap_tokens`` (or nothing reducible is left)."""
    if estimate_tokens_rough(text) <= cap_tokens:
        return text
    pieces = split_sections(text)
    for prefix, step in STEPS:
        for i, piece in enumerate(pieces):
            over = estimate_tokens_rough("".join(pieces)) - cap_tokens
            if over <= 0:
                return "".join(pieces)
            if piece.startswith(prefix):
                pieces[i] = step(piece, over)
    out = "".join(pieces)
    if estimate_tokens_rough(out) > cap_tokens:
        logger.info("compaction: summary stays at %d tokens, above the %d cap, in never-drop sections",
                    estimate_tokens_rough(out), cap_tokens)
    return out


class OversizedSummary(Exception):
    """The never-drop content alone does not fit the cap: the history is kept instead (REQ-015)."""


def fit_summary(build: Callable[[int], str], users_budget: int, cap_tokens: int) -> str:
    """``build(users_budget)`` shrunk to ``cap_tokens``. While it is still over, the User Messages budget
    (rendered characters) is lowered by the excess, so older messages are kept as quotes; at a zero budget
    still over, ``OversizedSummary``."""
    while True:
        out = shrink_summary(build(users_budget), cap_tokens)
        over = estimate_tokens_rough(out) - cap_tokens
        if over <= 0:
            return out
        if users_budget <= 0:
            raise OversizedSummary("%d tokens over the %d-token cap in never-drop sections" % (over, cap_tokens))
        users_budget = max(0, users_budget - max(over * CHARS_PER_TOKEN, MIN_STEP_CHARS))
