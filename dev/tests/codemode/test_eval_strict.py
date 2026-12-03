"""Eval correctness from Astra review round 1 (REQ-029, REQ-030): strict reference checks, unknown
cost is never a measured zero, a zero baseline never crashes the gate, a partial run never passes,
and every agent is closed. No model is called: the agents are fakes at the model boundary."""

import argparse

from codemode.eval import cli, live, rollout_gate, run_eval, tasks


def test_reference_checks_refuse_contradictions_wrong_order_and_duplicates(tmp_path):
    port, word = tasks.by_id("s-read-port"), tasks.by_id("s-find-word")
    errors, users = tasks.by_id("b-most-errors"), tasks.by_id("b-old-users")
    right = ", ".join(tasks.OLD_USERS)

    assert port.check("The port is 8431.", tmp_path) and port.check("**8431**", tmp_path)
    assert not port.check("8431 appears in a comment, but the port actually used is 9000.", tmp_path)
    assert word.check("beta.py", tmp_path) and not word.check("beta.py or alpha.py", tmp_path)
    assert errors.check("app17.log", tmp_path) and not errors.check("app17.log, then app03.log", tmp_path)
    assert users.check(right, tmp_path)
    assert not users.check(", ".join(reversed(tasks.OLD_USERS)), tmp_path)
    assert not users.check(right + ", " + tasks.OLD_USERS[0], tmp_path)


def test_a_number_only_answer_is_accepted_in_the_shapes_models_give_and_a_second_number_is_not(tmp_path):
    shapes = ["1429", "1,429", "1429.0", "**1429**", "The answer is 1429."]

    assert all(tasks._number(shape, tmp_path, 1429) for shape in shapes), shapes
    assert not tasks._number("1429 of 5000", tmp_path, 1429) and not tasks._number("1,430", tmp_path, 1429)
    assert not tasks._number("1429.5", tmp_path, 1429) and not tasks._number("no number", tmp_path, 1429)
    for task_id in ("s-read-port", "s-line-count", "b-sum-numbers", "b-failed-rows"):
        assert "Answer with the number only." in tasks.by_id(task_id).prompt(tmp_path)


class Agent:
    """Model boundary stand-in: answers the port task; usage like a Hermes agent; records close()."""

    closed: list[str] = []

    def __init__(self, mode, session_id, cwd, status="estimated", cost=0.02, tokens=100):
        self.session_id, self.session_cost_status, self.session_estimated_cost_usd = session_id, status, cost
        self.session_input_tokens = self.session_cache_write_tokens = self.session_cache_read_tokens = tokens

    def run_conversation(self, prompt):
        return {"final_response": "8431", "messages": []}

    def close(self):
        Agent.closed.append(self.session_id)


def test_an_unpriced_route_is_unknown_cost_and_cannot_pass_the_short_cost_gate(tmp_path):
    unpriced = live.make_runner(lambda m, s, c: Agent(m, s, c, status="unknown", cost=0.0), tmp_path / "u")
    free = live.make_runner(lambda m, s, c: Agent(m, s, c, status="included", cost=0.0), tmp_path / "f")
    task = {"id": "s-read-port", "class": "short"}

    unknown_record, free_record = unpriced(task, "on"), free(task, "on")
    verdict = rollout_gate(run_eval([task], unpriced, repeats=1))

    assert unknown_record["cost"] is None and free_record["cost"] == 0.0
    assert not verdict.passed and any("cost" in r and "unknown" in r for r in verdict.reasons)


def _report(direct_cost, on_cost):
    def runner(task, mode):
        return {"accepted": True, "fresh_tokens": 1000 if mode == "direct" else 100, "cached_tokens": 0,
                "cost": direct_cost if mode == "direct" else on_cost, "seconds": 1.0, "calls": 1}
    return run_eval([{"id": "s-read-port", "class": "short"}], runner, repeats=1)


def test_a_zero_cost_baseline_reports_absolute_costs_instead_of_crashing():
    rise, both_free = rollout_gate(_report(0.0, 0.01)), rollout_gate(_report(0.0, 0.0))

    assert not rise.passed and any("0.0100" in r and "0.0000" in r for r in rise.reasons)
    assert both_free.passed, both_free.reasons


def test_a_partial_run_never_prints_a_passing_verdict(tmp_path, capsys):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    winning = lambda m, s, c: Agent(m, s, c, cost=0.02 if m == "direct" else 0.01,  # noqa: E731
                                    tokens=100 if m == "direct" else 10)

    code = cli.run(parser.parse_args(["--repeats", "1", "--tasks", "s-read-port"]), agent_factory=winning,
                   root=tmp_path, preflight=lambda factory, root: None)

    printed = capsys.readouterr().out
    assert code != 0 and "gate: passed" not in printed and "partial" in printed


def test_every_agent_is_closed_and_a_failed_construction_is_a_reported_rejected_attempt(tmp_path):
    Agent.closed.clear()
    made = []

    def factory(mode, session_id, cwd):
        if mode == "direct":
            raise RuntimeError("no credentials for the route")
        made.append(session_id)
        return Agent(mode, session_id, cwd)

    report = run_eval([{"id": "s-read-port", "class": "short"}], live.make_runner(factory, tmp_path), repeats=2)

    assert report["classes"]["short"]["direct"]["accepted"] == 0 and report["classes"]["short"]["on"]["runs"] == 2
    assert sorted(Agent.closed) == sorted(made) and len(made) == 2


def test_a_grouped_number_with_a_zero_decimal_part_is_the_number(tmp_path):
    assert tasks._number("294,047.0", tmp_path, 294047) and tasks._number("**294,047.00**", tmp_path, 294047)
    assert tasks._number("The total is 1,429.", tmp_path, 1429)
    assert not tasks._number("294,047.5", tmp_path, 294047) and not tasks._number("294,047.0 of 9", tmp_path, 294047)
