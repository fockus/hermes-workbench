"""Checkers for the progress watchdog (REQ-019, REQ-020, REQ-021).

Product surface (``keep-going/watchdog.py``):
``Watchdog(*, clock, effects, run_budget_seconds, stuck_turns=8, stuck_seconds=1800,
kanban_task_id=None, task_started_at=None)`` with ``on_turn(*, todo_revision=None,
file_mutated=False, tool_results=())`` called once per turn. ``effects`` carries the side effects:
``stop(report)``, ``block_task(task_id, report)``, ``write_handoff()``, ``continue_in_new_run()``.
``task_started_at`` is when the task's first run began (defaults to the watchdog's start).
"""

HOUR = 3600.0


class Clock:
    def __init__(self, now: float = 0.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class Effects:
    def __init__(self):
        self.log = []

    def stop(self, report):
        self.log.append(("stop", report))

    def block_task(self, task_id, report):
        self.log.append(("block_task", task_id, report))

    def write_handoff(self):
        self.log.append(("write_handoff",))

    def continue_in_new_run(self):
        self.log.append(("continue_in_new_run",))

    def names(self) -> list:
        return [e[0] for e in self.log]


def _make(p, *, budget=1e9, kanban=None, started=None):
    clock, effects = Clock(), Effects()
    dog = p.watchdog.Watchdog(clock=clock, effects=effects, run_budget_seconds=budget,
                              kanban_task_id=kanban, task_started_at=started)
    return dog, clock, effects


def _stuck_run(p, kanban=None) -> tuple:
    """Three turns with a novel result (the failing one already seen), then only the failing
    result every 10 s; returns (effects, the idle turn the run stopped at)."""
    dog, clock, effects = _make(p, kanban=kanban)
    for i in range(3):
        clock.now += 10
        dog.on_turn(tool_results=("progress-%d" % i, "FAIL: same"), todo_revision=1)
    for turn in range(1, 16):
        clock.now += 10
        dog.on_turn(tool_results=("FAIL: same",), todo_revision=1)
        if "stop" in effects.names():
            return effects, turn
    return effects, None


def check_req_019(p, tmp) -> list:
    v = []
    dog, clock, effects = _make(p)
    for i in range(100):
        clock.now += 400
        dog.on_turn(file_mutated=True, tool_results=("same",), todo_revision=1)
    if "stop" in effects.names():
        v.append("a run editing files every turn for 11 hours was stopped")
    effects, turn = _stuck_run(p)
    if turn is None:
        v.append("a run repeating one failing result for 15 turns was never stopped")
    elif not 8 <= turn <= 9:
        v.append("stopped after %d turns without progress, configured 8" % turn)
    reports = [e[1] for e in effects.log if e[0] == "stop"]
    if reports and not any(m in reports[0] for m in ("FAIL: same", "progress-2")):
        v.append("the stuck report names neither the repeated result nor the last progress")
    if "block_task" in effects.names():
        v.append("a run outside kanban tried to block a task")
    effects, turn = _stuck_run(p, kanban="t-42")
    blocks = [e for e in effects.log if e[0] == "block_task"]
    if not blocks or blocks[0][1] != "t-42" or not blocks[0][2]:
        v.append("a stuck kanban run did not block its task with the report")
    dog, clock, effects = _make(p)
    dog.on_turn(file_mutated=True, tool_results=("FAIL: same",))
    for _ in range(3):
        clock.now += 11 * 60
        dog.on_turn(tool_results=("FAIL: same",))
    if "stop" not in effects.names():
        v.append("33 minutes without progress did not stop the run")
    return v


def check_req_020(p, tmp) -> list:
    budget = 12 * HOUR
    dog, clock, effects = _make(p, budget=budget)
    v, seen_at = [], None
    for i in range(80):
        clock.now += 600
        dog.on_turn(file_mutated=True, tool_results=("edit %d" % i,))
        if seen_at is None and "write_handoff" in effects.names():
            seen_at = clock.now
    if seen_at is None:
        return ["no handoff was written by 13 hours of a 12-hour budget"]
    if not 0.8 * budget <= seen_at < 0.8 * budget + 600:
        v.append("the handoff came at %.0f s, expected the first turn at 80%% (%.0f s)" % (seen_at, 0.8 * budget))
    names = effects.names()
    if names.count("write_handoff") != 1 or names.count("continue_in_new_run") != 1:
        v.append("checkpoint effects %s, expected one handoff and one continuation" % names)
    elif names.index("continue_in_new_run") < names.index("write_handoff"):
        v.append("the run continued before the handoff was written")
    if "stop" in names:
        v.append("a progressing run was stopped at the checkpoint")
    return v


def check_req_021(p, tmp) -> list:
    dog, clock, effects = _make(p, started=-23 * HOUR)
    v = []
    for i in range(12):
        clock.now += 600
        dog.on_turn(file_mutated=True, tool_results=("edit %d" % i,))
        stopped = "stop" in effects.names()
        if clock.now < HOUR and stopped:
            return ["stopped at %.1f h of total task time, before 24 h" % (23 + clock.now / HOUR)]
    stops = [e for e in effects.log if e[0] == "stop"]
    if not stops:
        v.append("a task running 25 hours in total was not stopped")
    elif not stops[0][1]:
        v.append("the 24-hour stop reports no state")
    if "continue_in_new_run" in effects.names():
        v.append("a task past 24 hours was continued in a new run")
    return v
