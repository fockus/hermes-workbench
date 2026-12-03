"""Compaction evaluation and release gate (design C7; REQ-017, REQ-018).

- ``score_sessions``: force-compacts each session, asks every probe from the compacted context and
  grades the answer against the full session.
- ``compare_tasks``: runs each scripted task with and without compaction.
- ``session_verdicts``: the same per session, in session order, for the pairwise ``gate`` (``verdict``, AGR-058).
- ``gate``: the reasons to refuse enabling the engine.
- ``release_gate``: both engines scored, never-drop fields counted, the applied config checked.
- ``main``: the ``gate`` command over the sessions of ``--db`` (the synthetic database of ``synth``, AGR-046)
  and the scripted tasks of ``compaction.eval.tasks`` (in-process agents on the configured main model):

      bash scripts/hermes-python.sh -m compaction.eval.run gate --db <synthetic db> --sessions 10 --tasks 2

``--db`` is required and the user's ``$HERMES_HOME/state.db`` is refused (AGR-046). The command reads the database read-only and never writes the Hermes config. Probes and the judge run
on ``JUDGE_TASK``'s pinned client (``live``); the compactions use the configured compression model, as in
production, and the scripted tasks the main model as the CLI resolves it: all of them gpt-6-luna via
openai-codex (AGR-059), so the flash retry is off. Routes are checked first; from then until the command
returns, the egress tripwire (``egress``) refuses every request outside AGR-059, and the report ends with
its per-route counts. The applied config is checked without its compression route (``GATE_CONFIG``).
"""
from __future__ import annotations

import argparse
import contextlib
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from compaction.eval import artifacts, egress, live, probes, scan, tasks
from compaction.eval.live import CONTEXT_CHARS, JUDGE_TASK, LiveModel, ask, cli_route, route_problems  # noqa: F401
from compaction.eval.verdict import Verdicts, gate, pairwise
from compaction.plugin import engine, retry

logger = logging.getLogger(__name__)

MIN_SESSIONS, MAX_SESSIONS = 10, 20
MIN_TASKS, MAX_TASKS = 2, 3
MIN_MESSAGES = 40
EVAL_CONTEXT_LENGTH = 272_000  # the main model's window the engine was tuned on
# AGR-059: the gate compresses on its eval route (live.ALLOWED_ROUTES), not the tuned production summary model
GATE_CONFIG = tuple((path, want) for path, want in engine.APPLIED_CONFIG if path[:2] != ("auxiliary", "compression"))

Messages = list[dict[str, Any]]


def session_verdicts(sessions: list, compact: Callable, answer: Callable, grade: Callable,
                     record: Optional[Callable] = None) -> Verdicts:
    """``{category: [grade per session, in session order]}``: ``answer(compacted, category)``, ``grade(full,
    category, answer)`` (None where it cannot judge). ``record(full, compacted, answers, verdicts)`` gets each
    session's evidence."""
    if not MIN_SESSIONS <= len(sessions) <= MAX_SESSIONS:
        raise ValueError("%d sessions given; %d to %d required" % (len(sessions), MIN_SESSIONS, MAX_SESSIONS))
    out: Verdicts = {c: [] for c in probes.CATEGORIES}
    for session in sessions:
        compacted = compact(probes.Session(session, getattr(session, "session_id", ""), getattr(session, "future", ())))
        answers = {c: answer(compacted, c) for c in probes.CATEGORIES}
        verdicts = {c: grade(session, c, answers[c]) for c in probes.CATEGORIES}
        for category, verdict in verdicts.items():
            out[category].append(None if verdict is None else bool(verdict))
        if record is not None:
            record(session, compacted, answers, verdicts)
    return out


def shares(verdicts: Verdicts) -> dict[str, float]:
    """``{category: share of sessions graded right}``; a category left unjudged in some session is left out."""
    return {c: sum(v) / len(v) for c, v in verdicts.items() if v and None not in v}


def score_sessions(sessions: list, compact: Callable, answer: Callable, grade: Callable,
                   record: Optional[Callable] = None) -> dict[str, float]:
    """``{category: share of sessions graded right}`` (``session_verdicts``); an unjudged category is left out."""
    return shares(session_verdicts(sessions, compact, answer, grade, record))


def compare_tasks(tasks: list, run_task: Callable) -> dict:
    """``{task: {"with": outcome, "without": outcome}}`` from ``run_task(task, compaction)``."""
    if not MIN_TASKS <= len(tasks) <= MAX_TASKS:
        raise ValueError("%d tasks given; %d to %d required" % (len(tasks), MIN_TASKS, MAX_TASKS))
    return {task: {"with": run_task(task, True), "without": run_task(task, False)} for task in tasks}


def _score(scores: dict[str, float], category: str) -> str:
    return "%.2f" % scores[category] if category in scores else "-"


def _row(category: str, stock: dict[str, float], ours: dict[str, float], tally: dict[str, tuple[int, int]]) -> str:
    wins, losses = tally.get(category, ("-", "-"))
    return "%-20s %6s %8s %5s %6s" % (category, _score(stock, category), _score(ours, category), wins, losses)


def release_gate(sessions: list, stock_compact: Callable, our_compact: Callable, answer: Callable,
                 grade: Callable, config: Any, record: Optional[Callable] = None) -> tuple[str, list[str]]:
    """``(report, reasons to refuse)`` for both engines on ``sessions`` and the applied Hermes ``config``;
    ``record(engine, full, compacted, answers, verdicts)`` gets each (session, engine)'s evidence."""
    runs = []

    def ours(messages: Messages) -> Messages:
        out = our_compact(messages)
        runs.append((messages, out))
        return out

    def evidence(name: str) -> Optional[Callable]:
        return None if record is None else lambda *row: record(name, *row)

    stock_verdicts = session_verdicts(sessions, stock_compact, answer, grade, evidence("stock"))
    our_verdicts = session_verdicts(sessions, ours, answer, grade, evidence(engine.ENGINE_NAME))
    kept = probes.never_drop_kept(runs)
    reasons = gate(stock_verdicts, our_verdicts, kept) + engine.check_config(config, GATE_CONFIG)
    stock_scores, our_scores, tally = shares(stock_verdicts), shares(our_verdicts), pairwise(stock_verdicts, our_verdicts)
    lines = ["%-20s %6s %8s %5s %6s" % ("category", "stock", engine.ENGINE_NAME, "wins", "losses")]
    lines += [_row(c, stock_scores, our_scores, tally) for c in probes.CATEGORIES]
    lines.append("never-drop fields kept: %.1f %% over %d sessions (File Index and User Messages checked exactly; "
                 "the model's sections present and written, their content graded by the probes)" % (100 * kept, len(sessions)))
    lines += ["REFUSED: %s" % r for r in reasons] or ["PASS: context.engine: %s may be enabled" % engine.ENGINE_NAME]
    return "\n".join(lines), reasons


def load_sessions(db_path: Path, count: int, min_messages: int = MIN_MESSAGES) -> list[probes.Session]:
    """Up to ``count`` of the longest sessions in ``state.db`` (read-only), each cut before a tool call; a
    session in which a secret may hide (``scan``) is skipped, logged by id and count only (AGR-031)."""
    from hermes_state import SessionDB
    from hermes_state_holders import read_only_db_uri

    with contextlib.closing(sqlite3.connect(read_only_db_uri(db_path), uri=True)) as con:
        ids = [row[0] for row in con.execute(
            "SELECT session_id FROM messages WHERE active = 1 GROUP BY session_id HAVING COUNT(*) >= ? "
            "ORDER BY COUNT(*) DESC, session_id LIMIT ?", (min_messages, MAX_SESSIONS * 2))]
    db = SessionDB(Path(db_path), read_only=True)
    try:
        sessions = []
        for sid in ids:
            messages = db.get_messages_as_conversation(sid, include_compacted=True)
            found = scan.hits(messages)
            if found:
                logger.warning("compaction gate: session %s skipped: %d possible secret(s)", sid, found)
            elif len(sessions) < count:
                session = probes.split_session(messages, sid)
                sessions += [session] if session else []
        return sessions
    finally:
        db.close()


def _compactor(make: Callable[[], Any]) -> Callable[[Messages], Messages]:
    """A fresh compressor per session, bound to the source session (no session database: nothing is
    written), so its spill reads and recovery pointers are that session's."""
    def compact(messages: Messages) -> Messages:
        compressor = make()
        compressor.update_model(model=compressor.model or "main", context_length=EVAL_CONTEXT_LENGTH)
        sid = getattr(messages, "session_id", "") or ""
        compressor.bind_session_state(session_db=None, session_id=sid)
        return probes.Session(compressor.compress(list(messages), force=True), sid)  # the judge's affinity key
    return compact


def _stock() -> Any:
    """Stock under the same compression policy the quality engine reads (``policy``)."""
    from agent.context_compressor import ContextCompressor

    from compaction.plugin import policy

    return ContextCompressor(model="", threshold_percent=engine.THRESHOLD_PERCENT,
                             threshold_tokens_cap=engine.THRESHOLD_TOKENS_CAP, quiet_mode=True, **policy.configured())


def _quality() -> Any:
    return engine.new_engine().clone_for_agent()


def _hermes_config() -> Any:
    from hermes_cli.config import load_config_readonly

    return load_config_readonly() or {}


def task_report(count: int, route: Callable[[], dict]) -> list[str]:
    """One line per scripted task: its outcome with and without compaction; ``route()`` gives each run's agent route."""
    if not count:
        return []
    outcomes = compare_tasks(list(tasks.TASKS[:count]), lambda task, compaction: tasks.run_task(
        task, compaction, **route()))
    verdict = {True: "passed", False: "failed"}
    # a with-compaction run that never compacted proves nothing about compaction: never reported as passed,
    # but its failure is still shown
    return ["task %s: with compaction %s (%d compactions); without %s" % (
        task.name, verdict[o["with"]["passed"]] if o["with"]["compactions"] else (
            "not exercised" if o["with"]["passed"] else "failed, compaction not exercised"),
        o["with"]["compactions"], verdict[o["without"]["passed"]]) for task, o in outcomes.items()]


@contextlib.contextmanager
def _pinned_retry(route: Optional[dict]):
    """The engine's flash retry takes ``route`` (validated by the preflight) for the run, not a config re-read."""
    saved = engine.configured_retry_route
    engine.configured_retry_route = lambda: dict(route) if route else None
    try:
        yield
    finally:
        engine.configured_retry_route = saved


def main(argv: Optional[list[str]] = None, config: Any = None, task_route: Optional[Callable[[], dict]] = None) -> int:
    """The ``gate`` command; exit 0 when the engine may be enabled, 1 when refused, 2 on too few sessions or
    tasks or on an unroutable model, found before the first model call. ``task_route`` (default: the main
    route the CLI resolves) gives each scripted task run its ``AIAgent`` route."""
    parser = argparse.ArgumentParser(prog="compaction.eval.run")
    command = parser.add_subparsers(dest="command", required=True).add_parser(
        "gate", help="score stock and the quality engine on real sessions; refuse a category that loses "
                     "at least 2 more sessions than it wins (REQ-018)")
    command.add_argument("--db", type=Path, required=True,
                         help="session database: the synthetic one of compaction.eval.synth (AGR-046), never state.db")
    command.add_argument("--sessions", type=int, default=MIN_SESSIONS, help="10 to 20")
    command.add_argument("--min-messages", type=int, default=MIN_MESSAGES)
    command.add_argument("--tasks", type=int, default=MIN_TASKS, help="scripted tasks: 2 to 3, or 0 to skip them")
    command.add_argument("--out", type=Path, help="folder for one JSONL row per (session, engine): transcript, "
                         "answers, references, verdicts; never under ~/.hermes, ~/.claude or ~/.codex")
    args = parser.parse_args(argv)
    from compaction.eval.synth import is_state_db  # synth imports run: import at call time

    if is_state_db(args.db):
        print("compaction gate: %s is the Hermes state.db; the gate scores synthetic sessions only (AGR-046); "
              "no model was called" % args.db, file=sys.stderr)
        return 2
    refused = args.out is not None and artifacts.refusal(args.out)
    if refused:
        print("compaction gate: %s; no model was called" % refused, file=sys.stderr)
        return 2
    config = _hermes_config() if config is None else config
    try:
        problems = route_problems(config)
        if args.tasks and task_route is None and not problems:
            route = live.task_route()  # the real route, checked as the generator's is, before any session
            task_route = lambda: dict(route)  # noqa: E731
    except Exception as exc:  # an unresolvable main route: refuse before any model call
        problems = ["the scripted tasks' main route: %s" % exc]
    if problems:
        print("compaction gate: %s; no model was called" % "; ".join(problems), file=sys.stderr)
        return 2
    print(live.route_line(), flush=True)  # before the first model call, even through tee
    with egress.tripwire(live.approved_endpoints()) as counts, _pinned_retry(retry.retry_route(config)):
        try:
            return _gate(args, config, task_route)
        finally:  # the route evidence of the run, however it ends
            print("\n".join(egress.report(counts)))


def _gate(args: argparse.Namespace, config: Any, task_route: Optional[Callable[[], dict]]) -> int:
    sessions = load_sessions(args.db, args.sessions, args.min_messages)
    if len(sessions) < args.sessions:  # before any model call
        print("compaction gate: only %d clean sessions of the %d required in %s (see the skipped sessions above); "
              "no model was called" % (len(sessions), args.sessions, args.db), file=sys.stderr)
        return 2
    model = LiveModel()
    try:
        recorder = artifacts.Recorder(args.out, model) if args.out is not None else None
    except OSError as exc:
        print("compaction gate: --out %s: %s; no model was called" % (args.out, exc), file=sys.stderr)
        return 2
    try:
        report, reasons = release_gate(sessions, _compactor(_stock), _compactor(_quality), model.answer, model.grade,
                                       config, recorder.record if recorder else None)
    except ValueError as exc:
        print("compaction gate: %s (found %d long sessions in %s)" % (exc, len(sessions), args.db), file=sys.stderr)
        return 2
    try:
        report = "\n".join([report] + task_report(args.tasks, task_route))
    except ValueError as exc:
        print("compaction gate: %s" % exc, file=sys.stderr)
        return 2
    print(report + ("\nartifacts: %s" % recorder.path if recorder else ""))
    return 1 if reasons else 0


if __name__ == "__main__":
    sys.exit(main())
