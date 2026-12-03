"""End-to-end scenarios 1-3 of compaction-quality through a real in-process Hermes agent.

Hermes discovers the installed plugins in a private ``HERMES_HOME``, selects the ``quality`` engine from
``context.engine``, runs the file and terminal tools for real (the spill hook on every result) and
compacts when the 64K window fills. Fakes: the main model (a local endpoint scripted per test) and the
summary model ``call_llm``. No paid model is called.
"""
import json
import re

import cq_contract as cq
import pytest
from cq_e2e_host import SUMMARY, big_files, hermes_home, new_agent, scripted
from cq_fake_provider import FakeProvider

from agent.context_compressor import ContextCompressor


@pytest.fixture(autouse=True)
def clean_plugins():
    yield
    import hermes_cli.plugins as host_plugins

    host_plugins._reset_plugin_managers_for_tests()


def reads(paths):
    return [{"tool": "read_file", "args": {"path": str(p)}} for p in paths]


def summaries(script):
    """``call_llm`` steps: an Exception fails that call; the last step repeats."""
    def respond(n, kwargs):
        step = script[min(n, len(script)) - 1]
        if isinstance(step, Exception):
            raise step
        return cq.llm_response(step)
    return respond


def compacted_summary(agent_messages):
    return next((str(m["content"]) for m in reversed(agent_messages) if "## File Index" in str(m.get("content"))), "")


@pytest.mark.parametrize("case", ["astra", "flash-retry", "placeholder", "stock-changed"])
def test_REQ_001__engine_replaces_stock_and_falls_back_safely(monkeypatch, tmp_path, case):
    if case == "stock-changed":
        monkeypatch.setattr(ContextCompressor, "_augment_summary_lean", lambda self, summary: summary)
    with cq.captured_warnings() as warnings:
        hermes_home(monkeypatch, tmp_path)
    files = big_files(tmp_path / "work", 8)
    script = {"astra": [SUMMARY], "flash-retry": [RuntimeError("503"), SUMMARY],
              "placeholder": [RuntimeError("503")], "stock-changed": [SUMMARY]}[case]
    with FakeProvider(scripted(reads(files))) as provider, cq.fake_llm(summaries(script)) as calls:
        agent = new_agent(provider, "e2e-%s" % case)
        result = agent.run_conversation("Read the eight part files.", conversation_history=[])

    engine = agent.context_compressor
    if case == "stock-changed":
        assert type(engine) is ContextCompressor, "the stock compressor runs"
        assert any("stock compressor stays" in w.getMessage() for w in warnings)
        return
    assert type(engine).__name__ == "QualityCompressor" and engine.compression_count >= 1
    assert calls[0]["task"] == "compression" and not calls[0].get("model")
    if case == "flash-retry":
        assert (calls[1]["provider"], calls[1]["model"]) == ("opencode-go", "deepseek-v4.1-flash")
    summary = compacted_summary(result["messages"])
    assert ("deterministic fallback" in cq.content_of(result["messages"])) == (case == "placeholder")
    assert re.search(r"part\d\.log", summary.split("## File Index", 1)[1]) and "## Tool Journal" in summary


def test_REQ_007__summary_keeps_intent_files_errors_and_next_step(monkeypatch, tmp_path):
    hermes_home(monkeypatch, tmp_path)
    files = big_files(tmp_path / "work", 9)
    trace = "; ".join("print('trace line %03d')" % i for i in range(200))
    users = ["U%d: %s" % (i, " ".join("requirement-%d-%d" % (i, n) for n in range(600))) for i in (1, 2, 3)]  # ~11K chars each, all within the 40000 budget
    turns = [reads(files[:2]) + [
        {"tool": "write_file", "args": {"path": str(tmp_path / "work" / "new.py"), "content": "x = 1\n"}},
        {"tool": "patch", "args": {"path": str(files[0]), "old_string": "CODE: P-1", "new_string": "CODE: P-1b"}},
        {"tool": "terminal", "args": {"command": "python3 -c \"%s; raise SystemExit(1)\"" % trace}},
        {"content": "The parser test fails; next I read the remaining parts."}],
        reads(files[2:5]) + [{"content": "Parts 3 to 5 read."}], reads(files[5:]) + [{"content": "All read."}]]
    history = []
    with FakeProvider(scripted([])) as provider, cq.fake_llm(summaries([SUMMARY])) as calls:
        agent = new_agent(provider, "e2e-summary")
        for user, steps in zip(users, turns):
            provider.policy = scripted(steps)
            history = agent.run_conversation(user, conversation_history=history)["messages"]

    prompt = "\n".join(cq.prompt_text(call) for call in calls)  # every compaction's summary request
    assert "## Current Work" in prompt and "## Next Step" in prompt
    assert all("trace line %03d" % i in prompt for i in range(160, 200)), "the failed command's last 40 lines"
    summary = compacted_summary(history)
    index = summary.split("## File Index", 1)[1].split("\n## ", 1)[0]
    ops = {line.split(" — ")[0].rsplit("/", 1)[-1]: set(line.split(" — ")[1].split(";")[0].split(", "))
           for line in index.splitlines() if " — " in line}
    assert ops["part1.log"] == {"read", "edited"} and ops["new.py"] == {"created"} and ops["part2.log"] == {"read"}
    journal = summary.split("## Tool Journal", 1)[1].split("\n## ", 1)[0]
    assert "terminal(" in journal and " error" in journal
    assert "## Current Work" in summary and "## Next Step" in summary
    text = cq.content_of(history)
    assert all(u in text for u in users), "every user message is still verbatim in context"


def test_REQ_014__repeated_compactions_shrink_predictably(monkeypatch, tmp_path):
    hermes_home(monkeypatch, tmp_path)
    files = big_files(tmp_path / "work", 30)
    with FakeProvider(scripted(reads(files))) as provider, cq.fake_llm(summaries([SUMMARY])):
        agent = new_agent(provider, "e2e-long")
        result = agent.run_conversation("Read all thirty part files.", conversation_history=[])
        child_provider_policy = scripted(reads(files[:8]))
        provider.policy = child_provider_policy
        child = new_agent(provider, "e2e-child", parent_session_id="e2e-long")
        child_result = child.run_conversation("Subtask: read eight parts.", conversation_history=[])

    assert agent.context_compressor.compression_count >= 3
    summary = compacted_summary(result["messages"])
    assert cq.tokens(summary) <= 12_000
    for heading in ("## Goal", "## Constraints", "## Key Decisions", "## Current Work", "## Next Step",
                    "## File Index", "## Tool Journal", "## User Messages"):
        assert heading in summary, heading
    assert "part1.log" in summary.split("## File Index", 1)[1], "the first compaction's files are carried over"
    assert child.context_compressor is not agent.context_compressor and child.context_compressor.compression_count >= 1
    child_summary = compacted_summary(child_result["messages"])
    assert all(h in child_summary for h in ("## Current Work", "## Next Step", "## File Index", "## Tool Journal"))
    assert json.dumps(child_result["messages"])  # the child's history stays serialisable for its session row
