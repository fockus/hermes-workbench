"""Integration scenarios 1-3 of compaction-quality (REQ-001…008, 010…016, 022, 023).

Real wiring: ``compaction.plugin.register`` on a recording context, the installed Hermes
``ContextCompressor`` underneath, tool results through the registered spill hook. Fakes: the
summary model ``call_llm`` and a private in-process ``HERMES_HOME`` (helpers in ``cq_int_world``).
"""
import json
import re
import threading

import cq_contract as cq
import pytest
from cq_int_world import TEMPLATE_SUMMARY, Session, agent_engine, private_home, section, summary_text

from agent.context_compressor import ContextCompressor
from compaction.plugin import engine as engine_module
from compaction.plugin import register

FAIL = RuntimeError("upstream 503 from the summary provider")


def registered():
    ctx = cq.FakeContext()
    register(ctx)
    return ctx


def long_session(ctx, turns=40):
    s = Session(ctx)
    s.user("GOAL: fix the parser; constraint: no new deps")
    for i in range(turns):
        s.tool("read_file", {"path": "src/f%d.py" % i}, "line %d\n" % i * 900)
        s.user("user says %d" % i)
        s.assistant("ok %d" % i)
    return s


@pytest.mark.parametrize("case", ["astra", "flash-retry", "placeholder", "stock-changed", "concurrent"])
def test_REQ_001__engine_replaces_stock_and_falls_back_safely(monkeypatch, tmp_path, case):
    private_home(monkeypatch, tmp_path)
    if case == "stock-changed":
        monkeypatch.setattr(ContextCompressor, "_augment_summary_lean", lambda self, summary: summary)
        with cq.captured_warnings() as warnings:
            ctx = registered()
        assert ctx.engines == [] and "transform_tool_result" in ctx.hooks
        assert any("stock compressor stays" in w.getMessage() for w in warnings)
        return
    ctx = registered()
    eng = agent_engine(ctx)
    assert type(eng).__name__ == "QualityCompressor" and eng.threshold_tokens == 200_000  # 75 % of 272K, capped
    assert not eng.should_compress(199_999) and eng.should_compress(200_000)
    messages = long_session(ctx).messages
    script = {"astra": [TEMPLATE_SUMMARY], "flash-retry": [FAIL, TEMPLATE_SUMMARY], "placeholder": [FAIL, FAIL],
              "concurrent": [None, TEMPLATE_SUMMARY]}[case]
    entered, release = threading.Event(), threading.Event()

    def responder(n, kwargs):
        step = script[min(n, len(script)) - 1]
        if step is None:  # the first compaction holds the summary call open
            entered.set()
            release.wait(20)
            return cq.llm_response(TEMPLATE_SUMMARY)
        if isinstance(step, Exception):
            raise step
        return cq.llm_response(step)

    with cq.fake_llm(responder) as calls:
        if case == "concurrent":
            first = threading.Thread(target=eng.compress, args=(messages,), kwargs={"force": True})
            first.start()
            assert entered.wait(10)
            second_input = list(messages)
            out = eng.compress(second_input, force=True)
            release.set()
            first.join(20)
            assert out is second_input and len(calls) == 1, "the concurrent second compaction is skipped"
            return
        out = eng.compress(messages, force=True)

    assert calls[0]["task"] == "compression" and not calls[0].get("model"), "astra: the configured compression route"
    if case == "flash-retry":
        assert (calls[1]["provider"], calls[1]["model"]) == ("opencode-go", engine_module.RETRY_MODEL)
    assert len(calls) == {"astra": 1, "flash-retry": 2, "placeholder": 2}[case]
    text = summary_text(out)
    assert len(out) < len(messages) and ("deterministic fallback" in cq.content_of(out)) == (case == "placeholder")
    assert "src/f3.py" in section(text, "## File Index") and "read_file" in section(text, "## Tool Journal")
    assert "user says 3" in section(text, "## User Messages")
    assert engine_module.check_config({
        "compression": {"threshold": 0.75, "threshold_tokens": 200000, "codex_gpt55_autoraise": False,
                        "hygiene_hard_message_limit": 5000, "prepare_ahead": True},
        "auxiliary": {"compression": {"provider": "openai-codex", "model": "gpt-6.2-astra"}}}) == []


def scenario_two(ctx):
    """Three long user messages, 5 reads, 2 edits, 1 create, a failing test, a delegation notice, then filler."""
    s = Session(ctx)
    users = ["U%d: %s" % (i, ("requirement %d words " % i * 150).strip()) for i in (1, 2, 3)]
    s.user(users[0])
    for i in range(3):  # the protected head: the scenario's files all fall in the compacted middle
        s.tool("terminal", {"command": "git status %d" % i}, json.dumps({"output": "clean", "exit_code": 0}))
    for i in range(5):
        s.tool("read_file", {"path": "src/read%d.py" % i}, "content %d\n" % i * 50)
    s.tool("patch", {"path": "src/edit0.py", "old_string": "a", "new_string": "b"}, cq_ok())
    s.user(users[1])
    s.tool("patch", {"path": "src/edit1.py", "old_string": "a", "new_string": "b"}, cq_ok())
    s.tool("write_file", {"path": "src/new.py", "content": "x"}, cq_ok())
    trace = "\n".join("trace line %03d in tests/test_parser.py" % i for i in range(200))
    s.tool("terminal", {"command": "pytest tests/test_parser.py"}, json.dumps({"output": trace, "exit_code": 1}))
    s.user("[ASYNC DELEGATION BATCH COMPLETE] 2 subagents finished: summary of their work")
    s.user(users[2])
    for i in range(40):
        s.tool("terminal", {"command": "ls dir%d" % i}, json.dumps({"output": "dir%d/file\n" % i * 350, "exit_code": 0}))
        s.assistant("listed dir%d" % i)
    s.user("last turn: carry on")
    s.assistant("carrying on with the parser")
    return s, users


def cq_ok():
    return json.dumps({"success": True})


def test_REQ_007__summary_keeps_intent_files_errors_and_next_step(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    ctx = registered()
    s, users = scenario_two(ctx)
    eng = agent_engine(ctx)

    with cq.fake_llm(lambda n, kwargs: cq.llm_response(TEMPLATE_SUMMARY)) as calls:
        out = eng.compress(s.messages, force=True)

    prompt = cq.prompt_text(calls[0])
    assert "## Current Work" in prompt and "## Next Step" in prompt and "exact" in section(prompt, "## Next Step")
    assert all("trace line %03d" % i in prompt for i in range(160, 200)), "the failed test's last 40 lines"
    text = summary_text(out)
    assert "## Current Work" in text and "## Next Step" in text
    index = section(text, "## File Index")
    expected = {**{"src/read%d.py" % i: "read" for i in range(5)}, "src/edit0.py": "edited",
                "src/edit1.py": "edited", "src/new.py": "created"}
    rows = {line.split(" — ")[0][2:]: line for line in index.splitlines() if line.startswith("- ")}
    assert {p for p in rows if p in expected} == set(expected)
    assert all(op in rows[path] for path, op in expected.items())
    journal = [line for line in section(text, "## Tool Journal").splitlines() if line.startswith("- ")]
    assert 0 < len(journal) <= 20 and any("full output:" in line for line in journal), "spill paths in the journal"
    user_section = section(text, "## User Messages")
    assert out[1]["content"] == users[0], "the first user message stays verbatim in the protected head"
    assert users[1] in user_section and users[2] in user_section and "ASYNC DELEGATION" not in user_section
    assert "ASYNC DELEGATION" not in (eng._latest_user_task_snapshot(s.messages) or "")
    tail = out[[i for i, m in enumerate(out) if summary_text([m])][0] + 1:]
    assert [(m["role"], m["content"]) for m in tail[-2:]] == [("user", "last turn: carry on"),
                                                               ("assistant", "carrying on with the parser")]
    assert cq.tokens(cq.content_of(tail)) <= 25_000 + 2_000, "a 25000-token tail (plus the whole last turn)"


def run_compactions(eng, ctx, rounds, session_id, turns_per_round=60):
    """``rounds`` compactions of a growing run: each round adds turns, then compacts; the last summary."""
    s, history = Session(ctx, session_id), None
    s.user("GOAL: port the module; constraint: keep the public API")
    for r in range(rounds):
        for i in range(turns_per_round):
            n = r * turns_per_round + i
            s.tool("write_file" if n % 3 == 0 else "read_file", {"path": "pkg/r%d/m%d.py" % (r, i % 20)},
                   cq_ok() if n % 3 == 0 else "body %d\n" % n * 40)
            s.assistant("Completed action %d: handled pkg/r%d/m%d.py and verified it against the unit tests"
                        % (n, r, i % 20))
            if i % 15 == 0:
                s.user("round %d note %d: keep going" % (r, i))
        history = eng.compress(s.messages, force=True)
        s.messages = list(history)
    return summary_text(history)


def growing_summary(n, kwargs):
    """The model's summary: a long session log and hypotheses, plus every milestone and completed action it is shown."""
    prompt = cq.prompt_text(kwargs)
    milestones = list(dict.fromkeys(re.findall(r"^- Milestone[^\n]*", prompt, re.M)))
    actions = dict(sorted({int(k): v for k, v in re.findall(r"Completed action (\d+): ([^\n]*)", prompt)}.items()))
    log = "\n".join("- step %d: inspected the import graph and reran the focused tests" % i for i in range(500))
    hypotheses = "\n".join("- maybe %d: the loader caches a stale module between runs" % i for i in range(300))
    done = "\n".join(milestones + ["%d. Completed action %d: %s" % (i, k, v) for i, (k, v) in enumerate(actions.items(), 1)])
    return cq.llm_response(TEMPLATE_SUMMARY + "## Detailed Session Log\n" + log + "\n## Unverified / Working Hypotheses\n"
                           + hypotheses + "\n## Completed Actions\n" + done)


def test_REQ_014__repeated_compactions_shrink_predictably(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    ctx = registered()
    eng = agent_engine(ctx, "int-long")

    with cq.fake_llm(growing_summary):
        summary = run_compactions(eng, ctx, 8, "int-long")
        child = agent_engine(ctx, "int-child")
        child_summary = run_compactions(child, ctx, 1, "int-child")

    assert eng.compression_count == 8
    size = cq.tokens(summary)
    assert size <= 12_000
    for heading in ("## Goal", "## Constraints", "## Key Decisions", "## Current Work", "## Next Step",
                    "## File Index", "## User Messages"):
        assert heading in summary, heading
    assert "Milestone" in section(summary, "## Completed Actions")
    assert "Older calls (counts):" in section(summary, "## Tool Journal")
    assert "pkg/r0/" in section(summary, "## File Index") and "pkg/r7/" in section(summary, "## File Index")
    for heading in ("## Current Work", "## Next Step", "## File Index", "## Tool Journal", "## User Messages"):
        assert heading in child_summary, "the subagent summary has the same structure: %s" % heading

