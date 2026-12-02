"""The big task class (AGR-103): tasks where code mode can win, their own gate and ``--class big``.
Fake agents only; nothing calls a model."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from codemode.eval import cli, run_eval, tasks
from codemode.eval.big_gate import big_gate
from codemode.eval.big_tasks import BIG_TASKS

IDS = ["big-count-files", "big-pages-sum", "big-find-filter-write", "big-mass-edit", "big-log-summary"]


def _numbers(wd, pattern):
    return [int(m) for m in re.findall(pattern, (wd / "ledger.txt").read_text())]


def solve(task_id, wd, damage=False):
    """The reference outcome, written independently of the task module: act on the folder, return the answer."""
    if task_id == "big-count-files":
        right = sum("flagged" in p.read_text() for p in (wd / "files").iterdir())
    elif task_id == "big-pages-sum":
        right = sum(_numbers(wd, r"amount=(\d+)"))
    elif task_id == "big-log-summary":
        right = sum(int(m.group(1)) for m in re.finditer(r"level=ERROR svc=billing ms=(\d+)",
                                                         (wd / "server.log").read_text()))
    elif task_id == "big-find-filter-write":
        high = sorted(p.name for p in (wd / "inbox").rglob("*.note") if p.read_text().splitlines()[0] == "priority: high")
        (wd / "urgent.txt").write_text("\n".join(high[1:] if damage else high) + "\n")
        return "done"
    else:
        for index, p in enumerate(sorted((wd / "conf").glob("*.cfg"))):
            if not (damage and index == 0):
                p.write_text(p.read_text().replace("timeout=30", "timeout=60"))
        return "done"
    return str(right + 1 if damage else right)


def test_the_big_class_has_five_tasks_apart_from_the_twelve_task_protocol():
    assert [t.id for t in BIG_TASKS] == IDS and {t.cls for t in BIG_TASKS} == {"big"}
    assert len(tasks.TASK_SET) == 12 and not {t.id for t in tasks.TASK_SET} & set(IDS)
    assert tasks.by_id("big-mass-edit") is BIG_TASKS[3] and tasks.by_id("s-read-port").cls == "short"
    with pytest.raises(KeyError):
        tasks.by_id("nope")


def test_setup_builds_the_big_fixtures(tmp_path):
    for task in BIG_TASKS:
        (tmp_path / task.id).mkdir()
        task.setup(tmp_path / task.id)
    wd = lambda name: tmp_path / name  # noqa: E731
    assert len(list((wd("big-count-files") / "files").iterdir())) >= 150
    assert len((wd("big-pages-sum") / "ledger.txt").read_text().splitlines()) >= 10 * 500
    assert len(list((wd("big-find-filter-write") / "inbox").rglob("*.note"))) >= 30
    assert len(list((wd("big-mass-edit") / "conf").glob("*.cfg"))) >= 30
    assert len((wd("big-log-summary") / "server.log").read_text().splitlines()) >= 20_000
    assert "500 lines per page" in BIG_TASKS[1].prompt(wd("big-pages-sum"))


@pytest.mark.parametrize("task_id", IDS)
def test_each_check_accepts_the_reference_outcome_and_rejects_a_wrong_one(tmp_path, task_id):
    task = tasks.by_id(task_id)
    for name, damage in (("right", False), ("wrong", True), ("untouched", None)):
        wd = tmp_path / name
        wd.mkdir()
        task.setup(wd)
        answer = "I could not do it." if damage is None else solve(task_id, wd, damage)
        assert task.check(answer, wd) is (damage is False), name


def test_a_big_number_answer_is_taken_as_the_models_give_it(tmp_path):
    task = tasks.by_id("big-pages-sum")
    task.setup(tmp_path)
    right = solve("big-pages-sum", tmp_path)

    assert task.check("**{:,}**".format(int(right)), tmp_path) and not task.check(right + " of 9", tmp_path)


def _report(fresh, accepted=(True, True), missing=0, seconds=(2.0, 4.0)):
    def runner(task, mode):
        i = 0 if mode == "direct" else 1
        return {"accepted": accepted[i], "fresh_tokens": fresh[i], "cached_tokens": 0, "cost": 0.0,
                "seconds": seconds[i], "calls": 3, **({"usage_missing": missing} if i and missing else {})}

    return run_eval([{"id": "big-count-files", "class": "big"}], runner, repeats=2)


def test_big_gate_passes_on_a_thirty_five_percent_drop():
    verdict = big_gate(_report((1000, 650)))

    assert verdict.passed is True and verdict.reasons == ()


def test_big_gate_fails_on_a_twenty_percent_drop():
    verdict = big_gate(_report((1000, 800)))

    assert not verdict.passed and any("input tokens dropped 20.0%" in r for r in verdict.reasons)


def test_big_gate_fails_on_a_lower_accepted_rate():
    verdict = big_gate(_report((1000, 500), accepted=(True, False)))

    assert not verdict.passed and any("accepted rate" in r and "big" in r for r in verdict.reasons)


def test_big_gate_fails_on_missing_usage():
    verdict = big_gate(_report((1000, 500), missing=1))

    assert not verdict.passed and any("not covered by the usage counters" in r for r in verdict.reasons)


def test_big_gate_fails_when_the_big_class_did_not_run():
    run = {"accepted": True, "fresh_tokens": 1, "cached_tokens": 0, "cost": 0.0, "seconds": 1.0, "calls": 1}
    verdict = big_gate(run_eval([{"id": "s", "class": "short"}], lambda task, mode: run, repeats=1))

    assert not verdict.passed and any("big" in r for r in verdict.reasons)


def test_the_report_pins_p50_and_p95_seconds_for_the_big_class():
    seen = []

    def runner(task, mode):
        seen.append(mode)
        seconds = (2.0, 4.0)[seen.count(mode) - 1] if mode == "on" else 1.0
        return {"accepted": True, "fresh_tokens": 100, "cached_tokens": 0, "cost": 0.0, "seconds": seconds, "calls": 3}

    report = run_eval([{"id": "big-count-files", "class": "big"}], runner, repeats=2)

    on = report["classes"]["big"]["on"]
    text = cli.format_report(report, big_gate(report), "big_gate")

    assert on["p50_seconds"] == 3.0 and on["p95_seconds"] == pytest.approx(3.9)
    assert "p50_seconds" in text and "p95_seconds" in text and "gate applied: big_gate" in text


def test_big_gate_fails_when_neither_mode_accepted_an_attempt():
    verdict = big_gate(_report((1000, 400), accepted=(False, False)))

    assert not verdict.passed and any("no attempt was accepted" in r for r in verdict.reasons)


def test_the_mass_edit_check_rejects_extra_files_in_the_folder(tmp_path):
    task = tasks.by_id("big-mass-edit")
    for name in ("extra.cfg", "svc00.cfg.bak"):
        wd = tmp_path / name
        wd.mkdir()
        task.setup(wd)
        solve("big-mass-edit", wd)
        assert task.check("done", wd)
        (wd / "conf" / name).write_text("[svc]\n")
        assert not task.check("done", wd), name


class Agent:
    """Answers each big task as the reference does, in the work folder it was started in."""

    session_api_calls, session_input_tokens, session_cache_write_tokens = 2, 100, 0
    session_cache_read_tokens, session_cost_status, session_estimated_cost_usd = 0, "estimated", 0.0

    def __init__(self, mode, session_id, cwd):
        self.session_id, self.cwd = session_id, cwd

    def run_conversation(self, prompt):
        wd = Path(self.cwd)
        task_id = next((i for i in IDS if wd.name.startswith(i)), None)
        calls = [{"id": "a", "function": {"name": "read_file", "arguments": '{"path": "x"}'}}]
        tool = {"role": "tool", "tool_call_id": "a", "content": '{"content": "x"}'}
        return {"final_response": solve(task_id, wd) if task_id else "8431", "messages": [{"role": "assistant", "tool_calls": calls}, tool]}


def _run(tmp_path, *argv):
    parser = argparse.ArgumentParser()
    cli.setup(parser)
    out = tmp_path / "report.json"
    code = cli.run(parser.parse_args([*argv, "--repeats", "1", "--json", str(out)]), agent_factory=Agent,
                   root=tmp_path / "runs", preflight=lambda factory, root: None)
    return code, json.loads(out.read_text()) if out.exists() else None


def test_class_big_runs_only_the_big_tasks_judged_by_big_gate_and_writes_the_attempts(tmp_path, capsys):
    code, saved = _run(tmp_path, "--class", "big")

    printed = capsys.readouterr().out
    assert code == 1 and set(saved["classes"]) == {"big"} and "gate applied: big_gate" in printed
    assert {a["task"] for a in saved["attempts"]} == set(IDS) and len(saved["attempts"]) == 10
    assert all(a["accepted"] and a["tool_calls"][0]["name"] == "read_file" for a in saved["attempts"])
    assert any("input tokens dropped 0.0%" in r for r in saved["gate"]["reasons"])  # same tokens in both modes


def test_class_big_with_a_subset_of_tasks_is_diagnostics_only(tmp_path, capsys):
    code, saved = _run(tmp_path, "--class", "big", "--tasks", "big-mass-edit")

    assert code == 1 and saved["gate"]["partial"] is True and "partial run" in capsys.readouterr().out


def test_the_default_run_is_unchanged_and_refuses_big_ids(tmp_path, capsys):
    code, saved = _run(tmp_path, "--tasks", "big-mass-edit")

    printed = capsys.readouterr().out
    assert code == 2 and saved is None and "unknown eval task big-mass-edit" in printed

    code, saved = _run(tmp_path, "--tasks", "s-read-port")
    assert code == 1 and "gate applied: rollout_gate" in capsys.readouterr().out and "attempts" in saved
    code, _ = _run(tmp_path, "--class", "big", "--tasks", "s-read-port")
    assert code == 2


def test_the_partial_reason_names_the_gate_that_applied(tmp_path, capsys):
    _run(tmp_path, "--class", "big", "--tasks", "big-mass-edit")

    assert "the big_gate needs every task" in capsys.readouterr().out
    _run(tmp_path, "--tasks", "s-read-port")
    assert "the rollout_gate needs every task" in capsys.readouterr().out
