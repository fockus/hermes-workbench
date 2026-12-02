"""The summary that replaces history fits the 12000-token cap in its rendered form (REQ-015).

The rendered form is the carrier text as it sits in context, quoting included (``> `` on every user line,
the escapes). When the never-drop content cannot fit even with older user messages quoted, the history
is kept unchanged, as stock keeps it when a summary fails, instead of an oversized summary.

Real wiring: the engine from ``compaction.plugin.register`` over the installed Hermes ``ContextCompressor``;
the only fake is the summary model ``call_llm``.
"""
import cq_contract as cq
from cq_int_world import TEMPLATE_SUMMARY, Session, agent_engine, private_home, section, summary_text

from agent.model_metadata import estimate_tokens_rough
from compaction.plugin import register, sections, shrink


def _session(ctx, users=(), files=0):
    s = Session(ctx)
    s.user("GOAL: port the module")
    for i in range(3):  # the protected head
        s.tool("terminal", {"command": "git status %d" % i}, "clean")
    for text in users:
        s.user(text)
        s.assistant("noted")
    for i in range(files):
        s.tool("read_file", {"path": "src/a/rather/long/package/path/module_%04d.py" % i}, "x = %d\n" % i)
    for i in range(30):
        s.tool("read_file", {"path": "src/f%d.py" % i}, "line %d\n" % i * 900)
        s.user("user says %d" % i)
        s.assistant("ok %d" % i)
    s.user("carry on")
    s.assistant("carrying on")
    return s


def _compress(ctx, s, responder):
    eng = agent_engine(ctx)
    with cq.captured_warnings() as warnings, cq.fake_llm(responder) as calls:
        out = eng.compress(s.messages, force=True)
    return out, calls, warnings


def test_quoting_overhead_counts_toward_the_cap_and_older_messages_become_quotes(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    ctx = cq.FakeContext()
    register(ctx)
    lines = ["A-%s" % ("\n".join("a" for _ in range(9500))), "B-%s" % ("\n".join("b" for _ in range(9500)))]
    s = _session(ctx, users=lines)  # 38000 raw characters: 76000 once every line is quoted

    out, _, _ = _compress(ctx, s, lambda n, kwargs: cq.llm_response(TEMPLATE_SUMMARY))

    carrier = next(str(m["content"]) for m in out if "## User Messages" in str(m.get("content")))
    assert len(out) < len(s.messages) and estimate_tokens_rough(carrier) <= shrink.CAP_TOKENS
    users = section(summary_text(out), "## User Messages")
    assert sections.quote_lines(lines[1]) in users, "the newest message stays whole"
    assert "A-a" in users, "the older one is kept as its quote"


def test_never_drop_content_over_the_cap_keeps_the_history_without_a_retry(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    ctx = cq.FakeContext()
    register(ctx)
    s = _session(ctx)
    huge = TEMPLATE_SUMMARY.replace("fix the parser", "goal detail. " * 5000)

    out, calls, warnings = _compress(ctx, s, lambda n, kwargs: cq.llm_response(huge))

    assert [m.get("content") for m in out] == [m.get("content") for m in s.messages], "history kept"
    assert len(calls) == 1, "no flash retry: the deterministic content is what does not fit"
    assert any("cap" in w.getMessage() and "kept" in w.getMessage() for w in warnings)


def test_a_placeholder_whose_file_index_cannot_fit_keeps_the_history(monkeypatch, tmp_path):
    private_home(monkeypatch, tmp_path)
    ctx = cq.FakeContext()
    register(ctx)
    s = _session(ctx, files=1200)

    def fail(n, kwargs):
        raise RuntimeError("upstream 503 from the summary provider")

    out, calls, warnings = _compress(ctx, s, fail)

    assert len(calls) == 2, "astra, then the flash retry"
    assert [m.get("content") for m in out] == [m.get("content") for m in s.messages], "history kept"
    assert any("cap" in w.getMessage() and "kept" in w.getMessage() for w in warnings)
