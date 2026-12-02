"""Shrink products for the checker unit tests: a conforming priority shrink and broken variants."""
import re
from collections import Counter
from types import SimpleNamespace

import cq_contract as cq

LOG, HYP = "## Detailed Session Log", "## Unverified / Working Hypotheses"
ACTIONS, JOURNAL = "## Completed Actions", "## Tool Journal"


def _split(text: str) -> list:
    return [[h, b] for h, b in re.findall(r"^(## [^\n]*)\n(.*?)(?=^## |\Z)", text, re.M | re.S)]


def _join(parts: list) -> str:
    return "".join("%s\n%s" % (h, b) for h, b in parts)


def _roll_up(body: str) -> str:
    lines = [ln for ln in body.splitlines() if ln.strip()]
    if len(lines) <= 30:
        return body
    return "Milestones: %d earlier actions completed.\n%s\n\n" % (len(lines) - 30, "\n".join(lines[-30:]))


def _counts(body: str) -> str:
    lines = [ln for ln in body.splitlines() if ln.strip()]
    if len(lines) <= 20:
        return body
    older = Counter(ln[2:].split("(")[0] for ln in lines[:-20])
    summary = ", ".join("%s x%d" % kv for kv in sorted(older.items()))
    return "Older calls: %s\n%s\n\n" % (summary, "\n".join(lines[-20:]))


STEPS = [(LOG, lambda b: ""), (HYP, lambda b: ""), (ACTIONS, _roll_up), (JOURNAL, _counts)]


def shrink_summary(text: str, cap_tokens: int = 12000, steps=STEPS) -> str:
    parts = _split(text)
    for prefix, step in steps:
        if cq.tokens(_join(parts)) <= cap_tokens:
            break
        for part in parts:
            if part[0].startswith(prefix):
                part[1] = step(part[1])
    return _join(parts)


def truncating(text: str, cap_tokens: int = 12000) -> str:
    return text[-cap_tokens * 4:]


def no_journal_counts(text: str, cap_tokens: int = 12000) -> str:
    return shrink_summary(text, cap_tokens, steps=STEPS[:3])


def actions_before_hypotheses(text: str, cap_tokens: int = 12000) -> str:
    return shrink_summary(text, cap_tokens, steps=[STEPS[0], STEPS[2], STEPS[1], STEPS[3]])


def product(fn=shrink_summary):
    return SimpleNamespace(shrink=SimpleNamespace(shrink_summary=fn))
