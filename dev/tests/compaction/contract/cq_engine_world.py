"""Engine construction and histories shared by the engine and summary checkers.

The engine is reached the way Hermes reaches it: ``compaction.plugin.register(ctx)`` hands one
engine to ``ctx.register_context_engine``; each agent then gets ``clone_for_agent()`` followed by
``update_model(...)`` (agent/agent_init.py ``_build_context_engine``).
"""
import re

import cq_contract as cq

MODEL = "main-model"
FLASH = "deepseek-v4.1-flash"
NEVER_DROP_ENGINE = ("## File Index", "## Tool Journal", "## User Messages")


def registered(p) -> tuple:
    """``(engine, violations)`` — the single engine the plugin registers."""
    ctx = cq.FakeContext()
    p.plugin.register(ctx)
    if len(ctx.engines) != 1:
        return None, ["compaction.plugin registered %d context engines, expected 1" % len(ctx.engines)]
    return ctx.engines[0], []


def agent_engine(p, context_length: int = 272_000) -> tuple:
    engine, v = registered(p)
    if engine is None:
        return None, v
    clone = engine.clone_for_agent()
    clone.update_model(model=MODEL, context_length=context_length)
    return clone, []


def stock(context_length: int = 272_000):
    from agent.context_compressor import ContextCompressor

    ref = ContextCompressor(model=MODEL, threshold_percent=0.75, threshold_tokens_cap=200_000, quiet_mode=True)
    ref.update_model(model=MODEL, context_length=context_length)
    return ref


def history(turns: int = 40, out_chars: int = 8000) -> list:
    """A long session: each turn reads a file (8000-char result) and the user answers."""
    out = [{"role": "system", "content": "sys"}, {"role": "user", "content": "GOAL: fix the parser"}]
    for i in range(turns):
        cid = "c%d" % i
        out.append(cq.tool_call(cid, "read_file", {"path": "src/f%d.py" % i}))
        out.append(cq.tool_result(cid, ("line %d " % i * 2000)[:out_chars]))
        out.append({"role": "user", "content": "user says %d" % i})
        out.append({"role": "assistant", "content": "ok %d" % i})
    return out


def ok(text: str = "## Goal\nfix the parser"):
    return lambda n, kwargs: cq.llm_response(text)


def failing(n, kwargs):
    raise RuntimeError("upstream 503 from summary provider")


def section(text: str, heading: str) -> str:
    """Body under the first line starting with ``heading`` up to the next ``## `` line ('' if absent)."""
    m = re.search(r"^" + re.escape(heading) + r"[^\n]*\n(.*?)(?=^## |\Z)", text or "", re.M | re.S)
    return m.group(1) if m else ""


def summary_sections(messages: list, middle_path: str, middle_user: str) -> list:
    """Violations when the compacted output lacks the deterministic sections with their content."""
    text, v = cq.content_of(messages), []
    if middle_path not in section(text, "## File Index"):
        v.append("no ## File Index section naming %s" % middle_path)
    if "read_file" not in section(text, "## Tool Journal"):
        v.append("no ## Tool Journal section naming read_file")
    if middle_user not in section(text, "## User Messages"):
        v.append("no ## User Messages section holding %r" % middle_user)
    return v
