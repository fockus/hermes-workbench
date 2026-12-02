"""Scripted tasks with and without compaction (compaction-quality REQ-017, second half).

Each task runs in a real in-process Hermes ``AIAgent`` with its file tools on a temporary folder,
under a private ``HERMES_HOME`` set in-process. The fakes are the two model boundaries: the main
model is a local OpenAI-compatible endpoint driven by a scripted reader, the summary model is
``call_llm``. No paid model is called and the Hermes config is never written.
"""
import json
import re

import pytest

import agent.context_compressor as stock_module
from cq_fake_provider import CODE, FakeProvider, scripted_reader
from cq_offline import offline

from compaction.eval import run, tasks

@pytest.fixture(autouse=True)
def nothing_leaves_the_machine():
    """Every scripted-agent run here is offline: a non-loopback connection or lookup (title generation
    included) is refused and fails the test (Astra round 2)."""
    with offline() as refused:
        yield
    assert refused == [], "a model or network call left the machine"


@pytest.fixture
def private_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    (tmp_path / "hermes").mkdir()


@pytest.fixture
def summarizer(monkeypatch):
    """A faithful summary model: it keeps every CODE line and port setting of the turns it is given."""
    calls = []

    def call_llm(**kwargs):
        calls.append(kwargs)
        prompt = "\n".join(str(m.get("content")) for m in kwargs.get("messages") or [])
        kept = sorted(set(CODE.findall(prompt))) + sorted(set(re.findall(r"port=\d+", prompt)))
        from types import SimpleNamespace

        text = "## Goal\nCollect the codes.\n## Critical Context\n" + "\n".join(
            "CODE: %s" % k if not k.startswith("port=") else k for k in kept)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")])

    monkeypatch.setattr(stock_module, "call_llm", call_llm)
    return calls


def recording(policy, writes):
    """``policy`` with the content of each file it writes recorded in ``writes``."""
    def wrapped(messages):
        reply = policy(messages)
        writes.extend(json.loads(c["function"]["arguments"])["content"] for c in reply.get("tool_calls") or []
                      if c["function"]["name"] == "write_file")
        return reply
    return wrapped


@pytest.mark.parametrize("task", tasks.TASKS, ids=[t.name for t in tasks.TASKS])
def test_scripted_task_compacts_with_the_engine_and_not_without(private_home, summarizer, task):
    outcomes, writes = {}, {True: [], False: []}
    for compaction in (True, False):
        with FakeProvider(recording(scripted_reader(), writes[compaction])) as provider:
            outcomes[compaction] = tasks.run_task(task, compaction, **provider.agent_kwargs())

    assert outcomes[True]["compactions"] >= 1 and summarizer, "the engine compacted during the task"
    assert outcomes[False] == {**outcomes[False], "compactions": 0, "passed": True}, "the task is solvable uncut"
    report = task.expected[0][1]
    assert outcomes[True]["passed"] is (report in writes[True][-1]), "the verdict is the full ordered report check"
    assert outcomes[True]["api_calls"] > 0


def test_facts_lost_in_compaction_fail_the_task_only_with_compaction(private_home, monkeypatch):
    monkeypatch.setattr(stock_module, "call_llm", lambda **kw: (_ for _ in ()).throw(RuntimeError("503")))
    task = tasks.TASKS[0]
    outcomes = {}
    for compaction in (True, False):
        with FakeProvider(scripted_reader()) as provider:
            outcomes[compaction] = tasks.run_task(task, compaction, **provider.agent_kwargs())

    assert outcomes == {True: {**outcomes[True], "passed": False}, False: {**outcomes[False], "passed": True}}


def test_compare_tasks_reports_both_outcomes_per_task(private_home, summarizer):
    def run_one(task, compaction):
        with FakeProvider(scripted_reader()) as provider:
            return tasks.run_task(task, compaction, **provider.agent_kwargs())

    report = run.compare_tasks(list(tasks.TASKS), run_one)

    assert set(report) == set(tasks.TASKS)
    assert all(set(r) == {"with", "without"} and r["with"]["compactions"] >= 1 for r in report.values())
    assert all(r["without"]["passed"] for r in report.values())


def test_no_title_worker_starts_so_none_can_outlive_the_offline_scope(private_home, summarizer, monkeypatch):
    """judge-C G7: title generation is controlled at its entry point (``maybe_auto_title``) for every
    compaction test, so a delayed title request can never run after the offline scope ends."""
    import threading

    import agent.title_generator as titles

    started = []

    def delayed_title(*args, **kwargs):
        started.append(threading.current_thread().name)
        threading.Event().wait(2)  # a title request that would still be running after the test

    monkeypatch.setattr(titles, "auto_title_session", delayed_title)
    with FakeProvider(scripted_reader()) as provider:
        tasks.run_task(tasks.TASKS[0], False, **provider.agent_kwargs())

    assert started == [] and not [t for t in threading.enumerate() if t.name.startswith("auto-title")]
