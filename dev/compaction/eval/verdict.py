"""The release gate's decision rule (REQ-018, AGR-058): quality against stock session by session.

Per probe category a session is a win when quality is graded right and stock is not, a loss when stock is
right and quality is not. A category refuses enabling only when losses - wins >= ``LOSS_MARGIN``: with 10
binary one-sample answers per category a stock-identical engine fails "never below stock" in every category
about 98 % of the time (gate2-diagnosis § 4). The never-drop fields stay strict: anything below 100 % refuses.
"""
from __future__ import annotations

from typing import Optional

from compaction.eval import probes

LOSS_MARGIN = 2

Verdicts = dict[str, list[Optional[bool]]]  # {category: [verdict per session, in session order]}


def _scored(stock: Verdicts, ours: Verdicts, category: str) -> bool:
    s, o = stock.get(category), ours.get(category)
    return bool(s) and o is not None and len(s) == len(o) and None not in s and None not in o


def pairwise(stock: Verdicts, ours: Verdicts) -> dict[str, tuple[int, int]]:
    """``{category: (wins, losses)}`` of quality against stock, for each category both engines judged in
    every session."""
    return {c: (sum(o and not s for s, o in zip(stock[c], ours[c])),
                sum(s and not o for s, o in zip(stock[c], ours[c])))
            for c in probes.CATEGORIES if _scored(stock, ours, c)}


def gate(stock: Verdicts, ours: Verdicts, never_drop_kept: float) -> list[str]:
    """Why enabling the engine is refused: a category quality loses by ``LOSS_MARGIN`` more sessions than it
    wins, a category not judged in every session for both engines, or a never-drop field lost."""
    tally, reasons = pairwise(stock, ours), []
    for category in probes.CATEGORIES:
        if category not in tally:
            reasons.append("%s: not scored for both engines" % category)
            continue
        wins, losses = tally[category]
        if losses - wins >= LOSS_MARGIN:
            reasons.append("%s: quality won %d and lost %d of %d sessions against stock (refused at %d more "
                           "losses than wins)" % (category, wins, losses, len(stock[category]), LOSS_MARGIN))
    if never_drop_kept < 1.0:
        reasons.append("never-drop fields: %.1f %% kept, 100 %% required" % (100 * never_drop_kept))
    return reasons
