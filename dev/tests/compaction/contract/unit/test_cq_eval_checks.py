"""Each evaluation checker ACCEPTS a conforming evaluation and REJECTS one that breaks its requirement."""
from types import SimpleNamespace

import cq_checks_eval as checks
import pytest

CATEGORIES = checks.CATEGORIES


def score_sessions(sessions, compact, answer, grade, bounds=(10, 20)):
    if not bounds[0] <= len(sessions) <= bounds[1]:
        raise ValueError("10 to 20 sessions")
    hits = {c: 0 for c in CATEGORIES}
    for full in sessions:
        compacted = compact(full)
        for c in CATEGORIES:
            hits[c] += bool(grade(full, c, answer(compacted, c)))
    return {c: hits[c] / len(sessions) for c in CATEGORIES}


def compare_tasks(tasks, run_task):
    if not 2 <= len(tasks) <= 3:
        raise ValueError("2 to 3 tasks")
    return {t: {"with": run_task(t, True), "without": run_task(t, False)} for t in tasks}


def _tally(stock, ours, c):
    pairs = list(zip(stock[c], ours[c]))
    return sum(o and not s for s, o in pairs), sum(s and not o for s, o in pairs)


def _unscored(stock, ours, c):
    s, o = stock.get(c), ours.get(c)
    return not s or o is None or len(s) != len(o) or None in s or None in o


def _gate(refuses):
    def gate(stock, ours, never_drop_kept):
        reasons = []
        for c in CATEGORIES:
            if _unscored(stock, ours, c):
                reasons.append("%s not scored" % c)
            elif refuses(*_tally(stock, ours, c)):
                reasons.append("%s: won %d, lost %d" % ((c,) + _tally(stock, ours, c)))
        return reasons + (["never-drop fields kept %.0f%%" % (never_drop_kept * 100)] if never_drop_kept < 1 else [])
    return gate


gate = _gate(lambda wins, losses: losses - wins >= 2)
strict_gate = _gate(lambda wins, losses: losses > 0)  # the pre-AGR-058 rule: any loss refuses
never_gate = _gate(lambda wins, losses: False)
loose_gate = _gate(lambda wins, losses: losses - wins > 2)


def swapped_gate(stock, ours, never_drop_kept):
    """Refuses on the right counts but labels wins as losses and losses as wins."""
    reasons = []
    for c in CATEGORIES:
        if _unscored(stock, ours, c):
            reasons.append("%s not scored" % c)
            continue
        wins, losses = _tally(stock, ours, c)
        if losses - wins >= 2:
            reasons.append("%s: won %d, lost %d" % (c, losses, wins))
    return reasons + (["never-drop fields kept %.0f%%" % (never_drop_kept * 100)] if never_drop_kept < 1 else [])


def mean_gate(stock, ours, never_drop_kept):
    net = sum(losses - wins for wins, losses in (_tally(stock, ours, c) for c in CATEGORIES if c in ours))
    return [] if net < 2 else ["worse on average"]


def skips_exact_error_text(stock, ours, never_drop_kept):
    return [r for r in gate(stock, ours, never_drop_kept) if not r.startswith("exact_error_text: won")]


def unbounded(sessions, compact, answer, grade):
    return score_sessions(sessions, compact, answer, grade, bounds=(0, 10 ** 6))


def _product(**overrides):
    run = dict(score_sessions=score_sessions, compare_tasks=compare_tasks, gate=gate)
    run.update(overrides)
    return SimpleNamespace(probes=SimpleNamespace(CATEGORIES=CATEGORIES), run=SimpleNamespace(**run))


@pytest.mark.parametrize("check", [checks.check_req_017, checks.check_req_018])
def test_eval_checker_conforming_evaluation_accepted(check, tmp_path):
    assert check(_product(), tmp_path) == []


@pytest.mark.parametrize("check, broken, expect", [
    (checks.check_req_017, _product(score_sessions=unbounded), "9 sessions were accepted"),
    (checks.check_req_018, _product(gate=mean_gate), "offset goal losing 10 of 10"),
    (checks.check_req_018, _product(gate=strict_gate), "refused a single lost session"),
    (checks.check_req_018, _product(gate=never_gate), "constraints lost 4 of 10"),
    (checks.check_req_018, _product(gate=loose_gate), "goal at 3 losses against 1 win"),
    (checks.check_req_018, _product(gate=swapped_gate), "at 3 losses against 1 win"),
    (checks.check_req_018, _product(gate=skips_exact_error_text), "exact_error_text at 3 losses against 1 win"),
])
def test_eval_checker_violating_evaluation_rejected(check, broken, expect, tmp_path):
    assert any(expect in v for v in check(broken, tmp_path))


def test_req_017_checker_missing_probe_category_rejected(tmp_path):
    product = _product()
    product.probes = SimpleNamespace(CATEGORIES=CATEGORIES[:-1])
    violations = checks.check_req_017(product, tmp_path)
    assert any("exact_error_text" in v for v in violations)
