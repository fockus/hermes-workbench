"""``hermes recall keep``: one pass of the memory keeper, and the digest of what it changed.

State lives in ``<home>/recall/keeper/state.json``: the marks of the sources already read and the candidates not judged
yet. It is written after every source and every batch, so a pass that stops (a limit, a crash, no network) goes on
where it was next time; nothing is read or judged twice except the one step that was interrupted.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import cards, judge
from .distill import distill, forget_deleted, skipped

log = logging.getLogger(__name__)
SETTLED = 30 * 60  # a chat quiet for this long is taken as finished for now
FETCH = 400_000  # characters of new text asked of the service at once
BUDGET = 45 * 60  # seconds a pass may take; the cron job allows an hour
DIGEST = 12  # cards listed per digest


@dataclass
class Report:
    read: int = 0
    outcomes: list[tuple[str, judge.Outcome]] = field(default_factory=list)  # (project or "", outcome)
    problems: list[str] = field(default_factory=list)
    waiting: int = 0


class State:
    def __init__(self, home: Path):
        self.path = home / "recall" / "keeper" / "state.json"
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        self.marks: dict[str, str] = data.get("marks", {})
        self.queue: list[dict] = data.get("queue", [])

    def save(self) -> None:
        cards.write(self.path, json.dumps({"marks": self.marks, "queue": self.queue}, ensure_ascii=False, indent=1))


@contextlib.contextmanager
def lock(home: Path, wait: bool = False):
    """One writer of the card files at a time; yields False when another one works and ``wait`` is off."""
    path = home / "recall" / "keeper" / "lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        yield True


def keep(home: Path, client: Any, llm: Any, profile: str = "default", model: str | None = None) -> Report:
    report, state = Report(), State(home)
    deadline = time.monotonic() + BUDGET
    try:
        _read(home, client, llm, profile, state, report, deadline)
    except Exception as exc:  # noqa: BLE001 - what is already queued is judged all the same
        log.exception("memory keeper: reading stopped")
        report.problems.append("чтение новых чатов прервалось: %s" % _short(exc))
    try:
        _judge(home, llm, state, report, deadline, model)
    except Exception as exc:  # noqa: BLE001 - the queue stays for the next pass
        log.exception("memory keeper: judging stopped")
        report.problems.append("оценка прервалась: %s" % _short(exc))
    report.waiting = len(state.queue)
    return report


def _short(exc: Exception) -> str:
    return cards.one_line("%s: %s" % (type(exc).__name__, exc))[:200]


def _read(home: Path, client: Any, llm: Any, profile: str, state: State, report: Report, deadline: float) -> None:
    more = True
    while more and time.monotonic() < deadline:
        answer = client.changes(profile, state.marks, time.time() - SETTLED, FETCH)
        more = answer["more"]
        for source in answer["sources"]:
            if time.monotonic() >= deadline:
                return
            if not skipped(source):
                state.queue += distill(source, llm, home)
                report.read += 1
            state.marks[source["ref"]] = source["mark"]
            state.save()
        if answer["sessions"] is not None:  # None: state.db could not be read, so nothing counts as deleted
            forget_deleted(home, set(answer["sessions"]))


def _judge(home: Path, llm: Any, state: State, report: Report, deadline: float, model: str | None) -> None:
    projects = {c["project_id"] or "" for c in state.queue}
    projects |= {"" if base == cards.root(home, None) else base.parents[2].name for base in cards.all_roots(home)
                 if any((base / cards.INBOX).glob("m*.md"))}
    for project in sorted(projects):
        while time.monotonic() < deadline:
            batch = sorted((c for c in state.queue if (c["project_id"] or "") == project), key=lambda c: c["date"])[:judge.BATCH]
            library = cards.Library(cards.root(home, project or None))
            if not batch and not any(c.section == cards.INBOX for c in library.active()):
                break
            outcome = judge.judge(batch, library, llm, cards.next_id(home), model)
            for candidate in outcome.unanswered:
                candidate["tries"] = candidate.get("tries", 0) + 1
            again = [c for c in outcome.unanswered if c["tries"] < 2]
            state.queue = [c for c in state.queue if not any(c is b for b in batch) or any(c is a for a in again)]
            state.save()
            report.outcomes.append((project, outcome))
            if not batch:
                break  # only the inbox was left, and it was asked about once


def digest(report: Report) -> str:
    """What the user is told; '' when nothing changed."""
    added = [(p, c) for p, o in report.outcomes for c in o.added if c.status == cards.ACTIVE]
    updated = [(p, c) for p, o in report.outcomes for c in o.updated if c.status == cards.ACTIVE]
    replaced = [pair for _, o in report.outcomes for pair in o.replaced]
    dropped = sum(o.dropped for _, o in report.outcomes)
    lines: list[str] = []
    if added or updated or replaced:
        lines.append("Память: запомнил %d, уточнил %d, заменил %d, отсеял %d." % (len(added), len(updated), len(replaced), dropped))
        order = list(cards.TYPES)
        shown = sorted(added, key=lambda pair: (order.index(pair[1].type), pair[1].id))
        for kind in order:
            group = [(p, c) for p, c in shown[:DIGEST] if c.type == kind]
            if group:
                lines += ["", cards.PLURAL[kind] + ":"]
                lines += ["• %s %s%s" % (c.id, c.title, " (%s)" % p if p else "") for p, c in group]
        if len(shown) > DIGEST:
            lines.append("…и ещё %d." % (len(shown) - DIGEST))
        if updated:
            lines += ["", "Уточнено: " + "; ".join("%s %s" % (c.id, c.title) for _, c in updated[:5])]
        if replaced:
            lines += ["", "Заменено: " + "; ".join("%s → %s %s" % (old.id, new.id, new.title) for old, new in replaced[:5])]
        example = (added or updated or [("", replaced[0][1])])[0][1].id
        lines += ["", "Если что-то не так, напиши: «%s неверно, правильно так…» или «забудь %s»." % (example, example)]
    for problem in report.problems:
        lines += ["", "Память, сбой: %s. Продолжу в следующий раз." % problem]
    return "\n".join(lines).strip()
