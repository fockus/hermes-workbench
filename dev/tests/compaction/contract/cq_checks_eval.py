"""Checkers for the evaluation and release gate (REQ-017, REQ-018).

Product surface: ``compaction.eval.probes.CATEGORIES``;
``compaction.eval.run.score_sessions(sessions, compact, answer, grade) -> {category: score}``
(10–20 sessions, else ValueError; ``answer(compacted, category)``, ``grade(full, category, answer)``);
``compaction.eval.run.compare_tasks(tasks, run_task) -> {task: {"with": outcome, "without": outcome}}``
(2–3 tasks, else ValueError; ``run_task(task, compaction)``);
``compaction.eval.run.gate(stock, ours, never_drop_kept) -> list[str]`` — reasons to refuse enabling;
``stock``/``ours`` are ``{category: [verdict per session, in session order]}`` (REQ-018, AGR-058: a category
refuses only when quality loses at least 2 more sessions than it wins; never-drop below 100 % always refuses).
"""
CATEGORIES = ("goal", "constraints", "accepted_decisions", "rejected_decisions", "changed_files",
              "open_tasks", "next_step", "exact_error_text")


def _raises_value_error(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


def _sessions(n: int) -> list:
    return [[{"role": "user", "content": "session %d" % i}] for i in range(n)]


def check_req_017(p, tmp) -> list:
    v = []
    missing = set(CATEGORIES) - set(p.probes.CATEGORIES)
    if missing:
        v.append("probe categories missing: %s" % sorted(missing))
    compacted, answered, graded = [], [], []

    def compact(messages):
        compacted.append(messages[0]["content"])
        return [{"role": "system", "content": "COMPACTED " + messages[0]["content"]}]

    def answer(messages, category):
        answered.append(messages[0]["content"])
        return "A:" + category

    def grade(full, category, given):
        graded.append(full[0]["content"])
        index = int(full[0]["content"].split()[-1])
        return category == "goal" or (category == "next_step" and index % 2 == 0)

    scores = p.run.score_sessions(_sessions(12), compact, answer, grade)
    if sorted(compacted) != sorted("session %d" % i for i in range(12)):
        v.append("not every session was force-compacted exactly once")
    if not answered or any(not a.startswith("COMPACTED") for a in answered):
        v.append("probes were not answered from the compacted context")
    if not graded or any(g.startswith("COMPACTED") for g in graded):
        v.append("answers were not graded against the full history")
    want = {c: 0.0 for c in CATEGORIES} | {"goal": 1.0, "next_step": 0.5}
    got = {c: scores.get(c) for c in CATEGORIES}
    if got != want:
        v.append("per-category scores %s, expected %s" % (got, want))
    for n in (9, 21):
        if not _raises_value_error(lambda n=n: p.run.score_sessions(_sessions(n), compact, answer, grade)):
            v.append("%d sessions were accepted (10 to 20 required)" % n)
    runs = []

    def run_task(task, compaction):
        runs.append((task, compaction))
        return not (task == "t2" and compaction)

    outcomes = p.run.compare_tasks(["t1", "t2"], run_task)
    if sorted(runs) != [("t1", False), ("t1", True), ("t2", False), ("t2", True)]:
        v.append("tasks were not each run with and without compaction: %s" % sorted(runs))
    if outcomes != {"t1": {"with": True, "without": True}, "t2": {"with": False, "without": True}}:
        v.append("task outcomes %r do not report both runs" % (outcomes,))
    for tasks in (["t1"], ["t1", "t2", "t3", "t4"]):
        if not _raises_value_error(lambda tasks=tasks: p.run.compare_tasks(tasks, run_task)):
            v.append("%d tasks were accepted (2 to 3 required)" % len(tasks))
    return v


def _verdicts(**overrides) -> dict:
    """Both engines right in 10 sessions, a category's session list replaced by ``overrides``."""
    return {c: list(overrides.get(c, [True] * 10)) for c in CATEGORIES}


def _named(reasons, category: str, wins: int, losses: int) -> bool:
    """A reason names ``category`` and labels its counters: ``won <wins>`` and ``lost <losses>``."""
    import re

    return any(r.startswith(category) and re.search(r"\bwon\s+%d\b" % wins, r)
               and re.search(r"\blost\s+%d\b" % losses, r) for r in reasons or [])


def check_req_018(p, tmp) -> list:
    v = []
    mixed = _verdicts(goal=[True, False] * 5, next_step=[False] * 10)
    if p.run.gate(mixed, dict(mixed), 1.0):
        v.append("the gate refused an engine identical to stock")
    if p.run.gate(_verdicts(goal=[False] * 10), _verdicts(), 1.0):
        v.append("the gate refused an engine that wins sessions over stock")
    if p.run.gate(_verdicts(), _verdicts(goal=[False] + [True] * 9), 1.0):
        v.append("the gate refused a single lost session (2 more losses than wins required)")
    if p.run.gate(_verdicts(goal=[False, False] + [True] * 8), _verdicts(goal=[True, True, False, False, False]
                                                                        + [True] * 5), 1.0):
        v.append("the gate refused 3 losses against 2 wins (2 more losses than wins required)")
    if not _named(p.run.gate(_verdicts(), _verdicts(constraints=[False] * 4 + [True] * 6), 1.0), "constraints", 0, 4):
        v.append("the gate did not refuse (naming the category, wins and losses) when constraints lost 4 of 10")
    for c in CATEGORIES:
        if not _named(p.run.gate(_verdicts(**{c: [False] + [True] * 9}),
                                 _verdicts(**{c: [True, False, False, False] + [True] * 6}), 1.0), c, 1, 3):
            v.append("the gate did not refuse %s at 3 losses against 1 win" % c)
    wins_elsewhere = p.run.gate({c: [c == "goal"] * 10 for c in CATEGORIES},
                                {c: [c != "goal"] * 10 for c in CATEGORIES}, 1.0)
    if not _named(wins_elsewhere, "goal", 0, 10):
        v.append("the gate let wins in other categories offset goal losing 10 of 10")
    partial = {c: s for c, s in _verdicts().items() if c != "exact_error_text"}
    if not p.run.gate(_verdicts(), partial, 1.0) or not p.run.gate(_verdicts(), _verdicts(goal=[None] + [True] * 9), 1.0):
        v.append("the gate passed an engine with an unscored category")
    if not p.run.gate(_verdicts(goal=[False] * 10), _verdicts(), 0.99):
        v.append("the gate passed an engine that kept 99% of the never-drop fields")
    return v
