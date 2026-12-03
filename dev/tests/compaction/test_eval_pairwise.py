"""REQ-018 pairwise decision rule (AGR-058): quality and stock compared session by session per category.

A session is a win when quality is right and stock is not, a loss when stock is right and quality is not; a
category refuses enabling only when losses - wins >= 2. Never-drop stays strict. Fakes: answers and grades only.
"""
import random

from compaction.eval import probes, run

CATEGORIES = probes.CATEGORIES


def sessions(n=10):
    return [probes.Session([{"role": "user", "content": "task %d" % i}], "s%d" % i) for i in range(n)]


def verdicts(table):
    """``{category: [verdict per session]}`` from ``table[session][category]`` through the real scorer."""
    def answer(compacted, category):
        return table[int(compacted.session_id[1:])][category]

    return run.session_verdicts(sessions(len(table)), lambda m: m, answer, lambda full, c, given: given)


def parity_tables(seed, n=10, flip=0.1):
    """Stock and quality answer identically; in ``flip`` of the (session, category) pairs one engine, picked at
    random, is flipped (gate2-diagnosis § 6)."""
    rng = random.Random(seed)
    stock, ours = [], []
    for _ in range(n):
        s_row, o_row = {}, {}
        for c in CATEGORIES:
            s_row[c] = o_row[c] = rng.random() < 0.9
            if rng.random() < flip:
                row = s_row if rng.random() < 0.5 else o_row
                row[c] = not row[c]
        stock.append(s_row)
        ours.append(o_row)
    return stock, ours


def test_session_verdicts_keep_each_sessions_grade_in_session_order():
    table = [{c: i % 3 == 0 for c in CATEGORIES} for i in range(10)]

    got = verdicts(table)

    assert got == {c: [i % 3 == 0 for i in range(10)] for c in CATEGORIES}
    assert run.score_sessions(sessions(), lambda m: m, lambda m, c: table[int(m.session_id[1:])][c],
                              lambda f, c, a: a) == {c: 0.4 for c in CATEGORIES}


def test_a_parity_engine_with_seeded_flips_passes_the_category_rule_in_90_percent_of_runs():
    passed = 0
    for seed in range(50):
        stock, ours = parity_tables(seed)
        reasons = run.gate(verdicts(stock), verdicts(ours), 1.0)
        passed += not any(r.startswith("constraints:") for r in reasons)

    assert passed >= 45, "parity engine passed constraints in %d of 50 seeded runs" % passed


def test_an_engine_that_loses_the_constraint_in_4_of_10_sessions_is_refused_naming_its_wins_and_losses():
    stock = [{c: True for c in CATEGORIES} for _ in range(10)]
    ours = [dict(row, constraints=i >= 4) for i, row in enumerate(stock)]

    reasons = run.gate(verdicts(stock), verdicts(ours), 1.0)

    assert [r for r in reasons if r.startswith("constraints:")] == [
        "constraints: quality won 0 and lost 4 of 10 sessions against stock (refused at 2 more losses than wins)"]
    assert len(reasons) == 1


def test_one_more_loss_than_wins_passes_and_two_more_refuses():
    stock = {c: [True] * 10 for c in CATEGORIES}
    one = dict(stock, goal=[False] + [True] * 9)
    two = dict(stock, goal=[False, False, True] + [True] * 7)
    offset = {"goal": [True, False, False, False] + [True] * 6}
    offset_stock = {"goal": [False, True, True, True] + [True] * 6}

    assert run.gate(stock, one, 1.0) == []
    assert [r.split(":")[0] for r in run.gate(stock, two, 1.0)] == ["goal"]
    assert [r.split(":")[0] for r in run.gate(dict(stock, **offset_stock), dict(stock, **offset), 1.0)] == ["goal"]
    assert run.pairwise(dict(stock, **offset_stock), dict(stock, **offset))["goal"] == (1, 3)


def test_never_drop_below_100_percent_refuses_even_when_quality_wins_every_probe():
    stock = {c: [False] * 10 for c in CATEGORIES}
    ours = {c: [True] * 10 for c in CATEGORIES}

    assert run.gate(stock, ours, 1.0) == []
    assert run.gate(stock, ours, 0.99) == ["never-drop fields: 99.0 % kept, 100 % required"]


def test_a_category_left_unjudged_in_one_session_is_refused_as_not_scored():
    stock = {c: [True] * 10 for c in CATEGORIES}
    ours = dict(stock, goal=[None] + [True] * 9)
    partial = {c: v for c, v in stock.items() if c != "goal"}

    assert run.gate(stock, ours, 1.0) == ["goal: not scored for both engines"]
    assert run.gate(stock, partial, 1.0) == ["goal: not scored for both engines"]
