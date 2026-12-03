"""AGR-008 gate run (track GJ): a with-compaction task run that never compacted is reported as not exercised,
never as passed. (The OpenCode Go affinity-header case left with the judge route: AGR-059 moved the judge
to gpt-6-luna via openai-codex.)"""
from compaction.eval import run, tasks


def test_a_with_compaction_task_run_that_never_compacted_is_reported_not_exercised(monkeypatch):
    monkeypatch.setattr(tasks, "run_task", lambda task, compaction, **route: {
        "passed": True, "compactions": 0, "api_calls": 3})

    lines = run.task_report(2, dict)

    assert len(lines) == 2 and all("with compaction not exercised (0 compactions)" in line for line in lines)
    assert not any("with compaction passed" in line for line in lines)


def test_a_failed_with_compaction_task_run_that_never_compacted_is_reported_failed(monkeypatch):
    monkeypatch.setattr(tasks, "run_task", lambda task, compaction, **route: {
        "passed": False, "compactions": 0, "api_calls": 3})

    lines = run.task_report(2, dict)

    assert len(lines) == 2 and all("with compaction failed" in line and "not exercised" in line for line in lines)
