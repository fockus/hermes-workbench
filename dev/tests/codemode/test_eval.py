"""Paired A/B eval and rollout gate (spec Task 11; REQ-029, REQ-030). Plain Python: the model
boundary (a Hermes agent) is replaced by fake agents and fake runners; nothing calls a paid model."""

from __future__ import annotations

import argparse
import json

import pytest

from codemode.eval import cli, live, rollout_gate, run_eval, tasks

TASKS = [{"id": "t-short-1", "class": "short"}, {"id": "t-short-2", "class": "short"},
         {"id": "t-bulk-1", "class": "bulk_read"}]
# (class, mode) -> fresh tokens, cached tokens, calls, cost per run
BASE = {("short", "direct"): (1000, 200, 1, 0.010), ("short", "on"): (1100, 300, 2, 0.011),
        ("bulk_read", "direct"): (9000, 1000, 20, 0.090), ("bulk_read", "on"): (3000, 500, 2, 0.030)}
SECONDS = {"t-short-1": 1.0, "t-short-2": 2.0, "t-bulk-1": 10.0}


def fake_runner(table: dict, rejected: frozenset = frozenset()):
    runs: list[tuple[str, str]] = []

    def runner(task: dict, mode: str) -> dict:
        rep = sum(1 for r in runs if r == (task["id"], mode))
        runs.append((task["id"], mode))
        fresh, cached, calls, cost = table[(task["class"], mode)]
        return {"accepted": (task["id"], mode, rep) not in rejected, "fresh_tokens": fresh, "cached_tokens": cached,
                "cost": cost, "seconds": SECONDS[task["id"]] + rep, "calls": calls}

    return runner, runs


def scaled(tokens: float, short_cost: float) -> dict:
    table = dict(BASE)
    for cls in ("short", "bulk_read"):
        fresh, cached, calls, cost = BASE[(cls, "direct")]
        table[(cls, "on")] = (int(fresh * tokens), int(cached * tokens), calls,
                              cost * (short_cost if cls == "short" else 0.5))
    return table


def gate_for(table: dict, rejected: frozenset = frozenset()):
    runner, _ = fake_runner(table, rejected)
    return rollout_gate(run_eval(TASKS, runner, repeats=3))


def test_report_holds_the_metrics_of_every_class_and_mode():
    runner, _ = fake_runner(BASE, frozenset({("t-short-2", "on", 1)}))

    report = run_eval(TASKS, runner, repeats=3)

    short_on = report["classes"]["short"]["on"]
    assert short_on["runs"] == 6 and short_on["accepted_rate"] == pytest.approx(5 / 6)
    assert short_on["cost_per_accepted"] == pytest.approx(0.011 * 6 / 5)
    assert (short_on["fresh_input_tokens"], short_on["cached_input_tokens"], short_on["calls"]) == (6600, 1800, 12)
    # seconds of short/on: t-short-1 1,2,3 and t-short-2 2,3,4 -> sorted 1,2,2,3,3,4
    assert short_on["p50_seconds"] == pytest.approx(2.5)
    assert short_on["p95_seconds"] == pytest.approx(3.75)
    bulk_direct = report["classes"]["bulk_read"]["direct"]
    assert bulk_direct["accepted_rate"] == 1.0 and bulk_direct["cost_per_accepted"] == pytest.approx(0.090)
    assert bulk_direct["p50_seconds"] == pytest.approx(11.0)


def test_each_task_runs_three_times_per_mode_in_alternating_order():
    runner, runs = fake_runner(BASE)

    report = run_eval(TASKS, runner, repeats=3)

    for task in TASKS:
        seq = [mode for tid, mode in runs if tid == task["id"]]
        assert sorted(seq) == ["direct"] * 3 + ["on"] * 3
        assert {seq[0], seq[2], seq[4]} == {"direct", "on"}
    assert [tuple(o) for o in report["order"]] == [(tid, mode, rep) for (tid, mode), rep in
                                                    zip(runs, [r for r in range(3) for _ in range(6)])]


def test_gate_passes_at_forty_percent_fewer_tokens_same_acceptance_and_five_percent_short_cost():
    verdict = gate_for(scaled(0.6, 1.05))

    assert verdict.passed is True and verdict.reasons == ()


def test_gate_refuses_a_short_task_cost_rise_above_ten_percent():
    verdict = gate_for(scaled(0.6, 1.2))

    assert verdict.passed is False
    assert any("short" in r for r in verdict.reasons)


def test_gate_refuses_a_lower_accepted_rate():
    verdict = gate_for(scaled(0.6, 1.05), frozenset({("t-bulk-1", "on", 0)}))

    assert verdict.passed is False
    assert any("accepted" in r and "bulk_read" in r for r in verdict.reasons)


def test_gate_refuses_a_token_drop_below_thirty_percent():
    verdict = gate_for(scaled(0.8, 1.0))

    assert verdict.passed is False
    assert any("input tokens" in r for r in verdict.reasons)


def test_gate_refuses_a_report_without_short_tasks():
    runner, _ = fake_runner(scaled(0.6, 1.0))

    verdict = rollout_gate(run_eval(TASKS[2:], runner, repeats=3))

    assert verdict.passed is False and any("short" in r for r in verdict.reasons)


def test_a_malformed_run_record_names_the_task():
    with pytest.raises(ValueError, match="t-short-1"):
        run_eval(TASKS[:1], lambda task, mode: {"accepted": True}, repeats=1)


def test_task_set_has_twelve_tasks_with_short_and_bulk_classes(tmp_path):
    ids = [t.id for t in tasks.TASK_SET]

    assert len(ids) == 12 == len(set(ids))
    assert {"short", "bulk_read", "bulk_write"} <= {t.cls for t in tasks.TASK_SET}
    for task in tasks.TASK_SET:
        workdir = tmp_path / task.id
        workdir.mkdir()
        task.setup(workdir)
        assert str(workdir) in task.prompt(workdir)
        assert task.check("I could not do it.", workdir) is False


def test_reference_checks_accept_the_right_outcome_only(tmp_path):
    total = tasks.by_id("b-sum-numbers")
    total.setup(tmp_path)
    right = sum(int(p.read_text()) for p in (tmp_path / "data").iterdir())
    squares = tasks.by_id("w-squares")
    squares.setup(tmp_path)
    (tmp_path / "out").mkdir()
    for n in range(1, 13):
        (tmp_path / "out" / ("%d.txt" % n)).write_text(str(n * n))

    assert total.check("The sum is %d." % right, tmp_path) is True
    assert total.check("The sum is %d." % (right + 1), tmp_path) is False
    assert squares.check("done", tmp_path) is True
    (tmp_path / "out" / "7.txt").write_text("48")
    assert squares.check("done", tmp_path) is False


class FakeAgent:
    """The model boundary: answers the sum task from its files and reports usage like a Hermes agent."""

    made: list[dict] = []

    def __init__(self, mode: str, session_id: str, cwd: str):
        FakeAgent.made.append({"mode": mode, "session_id": session_id, "cwd": cwd})
        self.cwd = cwd
        self.session_input_tokens, self.session_cache_write_tokens = 700, 300
        self.session_cache_read_tokens, self.session_estimated_cost_usd = 2000, 0.0125

    def run_conversation(self, prompt: str) -> dict:
        from pathlib import Path

        data = Path(self.cwd) / "data"
        total = sum(int(p.read_text()) for p in data.iterdir())
        calls = [{"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}, {"role": "tool"},
                 {"role": "assistant", "tool_calls": [{"id": "c"}]}, {"role": "assistant", "content": "ok"}]
        return {"final_response": "The sum is %d." % total, "messages": calls}


class BrokenAgent(FakeAgent):
    def run_conversation(self, prompt: str) -> dict:
        raise RuntimeError("provider unreachable")


def test_live_runner_maps_agent_usage_and_checks_the_reference(tmp_path):
    FakeAgent.made.clear()
    runner = live.make_runner(FakeAgent, tmp_path)

    on = runner({"id": "b-sum-numbers", "class": "bulk_read"}, "on")
    direct = runner({"id": "b-sum-numbers", "class": "bulk_read"}, "direct")

    assert {k: v for k, v in on.items() if k != "evidence"} == {
        "accepted": True, "fresh_tokens": 1000, "cached_tokens": 2000, "cost": 0.0125, "seconds": on["seconds"],
        "calls": 3}
    assert direct["accepted"] is True
    sessions = [m["session_id"] for m in FakeAgent.made]
    assert [live.direct_baseline(s) for s in sessions] == [False, True]
    assert len(set(m["cwd"] for m in FakeAgent.made)) == 2


def test_live_runner_counts_a_crashed_agent_as_a_rejected_attempt(tmp_path):
    out = live.make_runner(BrokenAgent, tmp_path)({"id": "s-read-port", "class": "short"}, "on")

    assert out["accepted"] is False and out["cost"] == 0.0125


def test_cli_runs_the_selected_tasks_prints_the_report_and_the_gate(tmp_path, capsys):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    out_file = tmp_path / "report.json"
    args = parser.parse_args(["--repeats", "1", "--tasks", "b-sum-numbers", "--json", str(out_file)])

    code = cli.run(args, agent_factory=FakeAgent, root=tmp_path / "runs", preflight=lambda factory, root: None)

    printed = capsys.readouterr().out
    assert code == 1  # one bulk task, no short tasks: the gate cannot pass
    assert "bulk_read" in printed and "direct" in printed and "gate: not passed" in printed
    saved = json.loads(out_file.read_text())
    assert saved["classes"]["bulk_read"]["on"]["runs"] == 1 and saved["gate"]["passed"] is False


def test_cli_refuses_an_unknown_task_id(tmp_path, capsys):
    parser = argparse.ArgumentParser()
    cli.setup(parser)

    code = cli.run(parser.parse_args(["--tasks", "no-such-task"]), agent_factory=FakeAgent, root=tmp_path)

    assert code == 2 and "no-such-task" in capsys.readouterr().out
