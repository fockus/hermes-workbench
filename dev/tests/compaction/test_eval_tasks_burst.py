"""I-040: the gate run's main model read every file it knew of in one parallel burst; Hermes's per-turn
budget spilled the burst to disk and the with-compaction task never compacted. The fake main model here
reads the same way (every known unread file in one call, ``scripted_reader(burst=True)``) and bills
``len(json)/4`` prompt tokens of the messages and tool schemas, as a real provider does."""
import re

import pytest

import agent.context_compressor as stock_module
from cq_fake_provider import CODE, FakeProvider, scripted_reader
from cq_offline import offline

from compaction.eval import tasks


@pytest.fixture(autouse=True)
def nothing_leaves_the_machine():
    with offline() as refused:
        yield
    assert refused == [], "a model or network call left the machine"


@pytest.fixture
def private_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    (tmp_path / "hermes").mkdir()


@pytest.fixture
def summarizer(monkeypatch):
    """A faithful summary model: it keeps every CODE line and port setting it is given."""
    from types import SimpleNamespace

    def call_llm(**kwargs):
        prompt = "\n".join(str(m.get("content")) for m in kwargs.get("messages") or [])
        kept = sorted(set(CODE.findall(prompt))) + sorted(set(re.findall(r"port=\d+", prompt)))
        text = "## Goal\nCollect the codes.\n## Critical Context\n" + "\n".join(
            k if k.startswith("port=") else "CODE: %s" % k for k in kept)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")])

    monkeypatch.setattr(stock_module, "call_llm", call_llm)


@pytest.mark.parametrize("task", tasks.TASKS, ids=[t.name for t in tasks.TASKS])
def test_a_parallel_read_burst_still_compacts_the_with_compaction_task(private_home, summarizer, task):
    with FakeProvider(scripted_reader(burst=True), count_tools=True) as provider:
        outcome = tasks.run_task(task, True, **provider.agent_kwargs())

    assert outcome["compactions"] >= 1, "the with-compaction run compacted at least once"
    assert outcome["api_calls"] > 2, "the chained logs took one read call each"
