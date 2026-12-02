"""Synthetic long sessions for the AGR-008 gate (AGR-046): no user data.

Hermes agents (in-process ``AIAgent``, file and terminal toolsets, compaction off so the sessions stay
whole) work through the scripted coding tasks of ``synth_tasks``, one task per session in its own
temporary git repository, and persist their turns into a NEW session database that only the gate reads:

    bash scripts/hermes-python.sh -m compaction.eval.synth generate --db <new path> --sessions 12 --max-iterations 6
    bash scripts/hermes-python.sh -m compaction.eval.run gate --db <same path> --sessions 10 --tasks 2

Generation is a paid live run on the Codex subscription's cheapest model (``live.GENERATION_ROUTE``, AGR-052:
the main provider's credentials, another model). Its bounds (sessions, turns, ``max_iterations``
per turn and the call cap) are printed before the first model call; a turn starts only while its
``max_iterations`` fit in what is left of the cap. The preflight (``live.route_problems``) is the gate's; the
egress tripwire is the gate's plus that one route (``live.generation_endpoints``). The user's ``state.db`` is refused as the target, and no SessionDB may
open it while the agents run.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from compaction.eval import egress, live, run
from compaction.eval.synth_tasks import TASKS, SynthTask, new_session_id

# 6 at 7 turns: 12 x 7 x (6 + 2) = 672 calls, within the AGR-051/052 bound of 720 (luna spends ~3.3 a turn)
MAX_ITERATIONS, MAX_ITERATIONS_CAP = 6, 30
TURNS = len(TASKS[0].turns(Path("/")))


def turn_calls(max_iterations: int) -> int:
    """Main-route calls one turn may make: its iterations plus the toolless summary request Hermes sends,
    outside ``api_calls``, when the turn runs out of iterations, and its one retry on an empty summary
    (``chat_completion_helpers``: ``for retry_count in (0, 1)``)."""
    return max_iterations + 2


def call_cap(sessions: int, max_iterations: int) -> int:
    return sessions * TURNS * turn_calls(max_iterations)


def state_db() -> Path:
    """The user's Hermes session database (``$HERMES_HOME/state.db``)."""
    from hermes_constants import get_hermes_home

    return (get_hermes_home() / "state.db").resolve()


def _same(a: Path, b: Path) -> bool:
    """``a`` and ``b`` name one file: ``resolve()`` keeps the typed case, a case-insensitive volume does not."""
    return a.exists() and b.exists() and os.path.samefile(a, b)


def is_state_db(p: Path) -> bool:
    """``p`` is the user's ``state.db``, in any spelling the filesystem accepts."""
    return Path(p).resolve() == state_db() or _same(Path(p), state_db())


def live_profile(path: Path) -> Optional[Path]:
    """The live profile (``$HERMES_HOME`` with its ``state.db``, ``~/.hermes``, ``~/.claude``, ``~/.codex``)
    ``path`` lies under, in any spelling the filesystem accepts; None when it lies outside them all."""
    from hermes_constants import get_hermes_home

    resolved = Path(path).resolve()
    ancestors = [p for p in (resolved, *resolved.parents) if p.exists()]
    for profile in (get_hermes_home(), state_db().parent, *(Path.home() / name for name in (".hermes", ".claude", ".codex"))):
        if resolved.is_relative_to(Path(profile).resolve()) or any(_same(p, Path(profile)) for p in ancestors):
            return Path(profile)
    return None


def refusal(db_path: Path) -> Optional[str]:
    """Why ``db_path`` cannot take synthetic sessions: it is the user's ``state.db``, it lies under a live
    profile (``live_profile``) or it already exists."""
    if is_state_db(Path(db_path).resolve()):
        return "%s is the Hermes state.db; synthetic sessions go to a new database" % db_path
    profile = live_profile(db_path)
    if profile is not None:
        return "%s is under the live profile %s; synthetic sessions go outside it" % (db_path, profile)
    if Path(db_path).exists():
        return "%s already exists; synthetic sessions go to a new database" % db_path
    return None


@contextlib.contextmanager
def _state_db_closed(forbidden: Path):
    """No SessionDB may open ``forbidden`` (the default path included) while the agents run."""
    import hermes_state

    init = hermes_state.SessionDB.__init__

    def guarded(self, db_path=None, *args, **kwargs):
        if Path(db_path or hermes_state._default_db_path()).resolve() == forbidden:
            raise PermissionError("synthetic sessions: the Hermes state.db is not opened")
        init(self, db_path, *args, **kwargs)

    hermes_state.SessionDB.__init__ = guarded
    try:
        yield
    finally:
        hermes_state.SessionDB.__init__ = init


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def prepare_repo(task: SynthTask, repo: Path) -> Path:
    """``task``'s files committed in a new git repository at ``repo`` (identity set for this repo only)."""
    repo.mkdir(parents=True, exist_ok=True)
    for rel, text in task.files:
        (repo / rel).write_text(text)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "synthetic")
    _git(repo, "config", "user.email", "synthetic@example.invalid")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def hermes_agent(options: dict) -> Any:
    from run_agent import AIAgent

    agent = AIAgent(**options)
    agent.compression_enabled = False  # whole sessions: the gate compacts them itself
    return agent


def generate(db_path: Path, tasks: tuple, max_iterations: int, max_calls: int, route: dict,
             out: Callable[[str], None] = print, make_agent: Callable[[dict], Any] = hermes_agent) -> list[tuple[str, int]]:
    """``[(session id, messages)]`` of one session per task in ``db_path``; ``max_calls`` bounds the model calls."""
    from hermes_state import SessionDB
    from tools import terminal_tool

    problem = refusal(db_path)
    if problem:
        raise ValueError(problem)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    db, spent, results = SessionDB(Path(db_path)), 0, []
    try:
        with _state_db_closed(state_db()):
            for task in tasks:
                if spent + turn_calls(max_iterations) > max_calls:
                    break
                with tempfile.TemporaryDirectory(prefix="cq-synth-") as tmp:
                    repo = prepare_repo(task, Path(tmp) / task.name)
                    sid = new_session_id(task)
                    agent = make_agent(dict(
                        enabled_toolsets=["file", "terminal"], max_iterations=max_iterations, quiet_mode=True,
                        skip_context_files=True, skip_memory=True, skip_background_review=True,
                        save_trajectories=False, platform="cli", cwd=str(repo), session_id=sid, session_db=db,
                        **route))
                    history: list = []
                    # the terminal and file tools take the repo as this task's cwd, never the launch directory
                    terminal_tool.register_task_env_overrides(sid, {"cwd": str(repo)})
                    try:
                        for turn in task.turns(repo):
                            if spent + turn_calls(max_iterations) > max_calls:
                                break
                            result = agent.run_conversation(turn, conversation_history=history, task_id=sid)
                            calls = int(result.get("api_calls") or 0)
                            spent += calls + (2 if calls >= max_iterations else 0)
                            history = list(result.get("messages") or history)
                    finally:
                        terminal_tool.clear_task_env_overrides(sid)  # its overrides and its cwd record
                        getattr(agent, "close", lambda: None)()
                results.append((sid, len(db.get_messages_as_conversation(sid))))
                out("session %s: %d messages; %d model calls spent" % (results[-1] + (spent,)))
    finally:
        db.close()
    out("%d model calls spent of the %d allowed" % (spent, max_calls))
    return results


def _bounded(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        value = int(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError("%d is outside %d to %d" % (value, low, high))
        return value
    return parse


def main(argv: Optional[list[str]] = None, config: Any = None, route: Optional[dict] = None,
         make_agent: Callable[[dict], Any] = hermes_agent) -> int:
    """The ``generate`` command; 0 when the gate has enough long sessions, 1 when not, 2 when refused before
    any model call. ``route`` (default: ``live.generation_route()``) is the agents' ``AIAgent`` route."""
    parser = argparse.ArgumentParser(prog="compaction.eval.synth")
    command = parser.add_subparsers(dest="command", required=True).add_parser(
        "generate", help="paid live run: synthetic long sessions into a new session database")
    command.add_argument("--db", type=Path, required=True, help="a new database file, never the Hermes state.db")
    command.add_argument("--sessions", type=_bounded(12, len(TASKS)), default=12, help="12 to %d" % len(TASKS))
    command.add_argument("--max-iterations", type=_bounded(1, MAX_ITERATIONS_CAP), default=MAX_ITERATIONS,
                         help="model calls per turn, 1 to %d" % MAX_ITERATIONS_CAP)
    command.add_argument("--max-calls", type=_bounded(1, call_cap(len(TASKS), MAX_ITERATIONS_CAP)),
                         help="hard cap on model calls (default: sessions x turns x (max-iterations + 2))")
    args = parser.parse_args(argv)
    cap = args.max_calls or call_cap(args.sessions, args.max_iterations)
    provider, model = live.GENERATION_ROUTE
    print("synthetic sessions: %d sessions x %d turns x at most %d model calls per turn (iterations + up to two "
          "summary requests); at most %d model calls on %s via %s (hard cap), into %s"
          % (args.sessions, TURNS, turn_calls(args.max_iterations), cap, model, provider, args.db), flush=True)
    problem = refusal(args.db)
    if problem:
        print("synthetic sessions refused: %s; no model was called" % problem, file=sys.stderr)
        return 2
    config = run._hermes_config() if config is None else config
    try:
        problems = live.route_problems(config)
        if route is None and not problems:
            route = live.generation_route()
    except Exception as exc:  # an unresolvable generation route: refuse before any model call
        problems = ["the generation route: %s" % exc]
    if problems:
        print("synthetic sessions: %s; no model was called" % "; ".join(problems), file=sys.stderr)
        return 2
    with egress.tripwire(live.generation_endpoints()) as counts:
        try:
            results = generate(args.db, TASKS[:args.sessions], args.max_iterations, cap, route, make_agent=make_agent)
        finally:
            print("\n".join(egress.report(counts)))
    long = sum(n >= run.MIN_MESSAGES for _, n in results)
    print("%d of %d sessions have at least %d messages; next: bash scripts/hermes-python.sh -m compaction.eval.run "
          "gate --db %s --sessions %d --tasks 2" % (long, len(results), run.MIN_MESSAGES, args.db, run.MIN_SESSIONS))
    return 0 if long >= run.MIN_SESSIONS else 1


if __name__ == "__main__":
    sys.exit(main())
