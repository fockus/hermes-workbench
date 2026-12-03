"""Machine-checkable completion rules. Only trusted readers construct Evidence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Verdict = Literal["done", "unknown", "incomplete", "waiting_human"]
_KINDS = {"check", "delivery", "review", "approval"}


@dataclass(frozen=True)
class Criterion:
    kind: str
    label: str
    version: str = ""

    def __post_init__(self):
        if (self.kind not in _KINDS or not isinstance(self.label, str) or not self.label.strip()
                or len(self.label) > 400 or not isinstance(self.version, str) or len(self.version) > 160
                or (self.kind == "check") != bool(self.version)):
            raise ValueError("invalid completion criterion")


@dataclass(frozen=True)
class Evidence:
    kind: str
    label: str
    version: str
    reference: str
    passed: bool


def decide(criteria: tuple[Criterion, ...], evidence: list[Evidence]) -> Verdict:
    pending = review = failed = False
    for criterion in criteria:
        matches = [item.passed for item in evidence if item.reference and
                   (item.kind, item.label, item.version) == (criterion.kind, criterion.label, criterion.version)]
        if criterion.kind == "approval" and (not matches or not all(matches)):
            return "waiting_human"
        if matches and not all(matches):
            failed = True
        elif not matches:
            if criterion.kind == "review":
                review = True
            else:
                pending = True
    if failed:
        return "incomplete"
    return "unknown" if pending or review or not criteria else "done"
