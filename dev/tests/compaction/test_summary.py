"""Summary template, error tails, tail budget, deterministic sections and priority shrink
(compaction-quality Task 4: REQ-007, REQ-011, REQ-013, REQ-014, REQ-015; REQ-006/012/022 via the
lean augment seam).

Runs against the installed Hermes ``ContextCompressor``; the only fake is the summary-model
boundary ``call_llm``, which records every request so a test can read the prompt it was given.
"""
import json
import re
from types import SimpleNamespace

import pytest

import agent.context_compressor as stock_module
from agent.context_compressor import ContextCompressor
from agent.model_metadata import estimate_tokens_rough

STOCK_USER_HEADING = "## User Messages (verbatim, newest first)"


def agent_engine(window=272_000):
    from compaction.plugin import register

    ctx = SimpleNamespace(engines=[], register_hook=lambda *a, **k: None)
    ctx.register_context_engine = ctx.engines.append
    register(ctx)
    clone = ctx.engines[0].clone_for_agent()
    clone.update_model(model="main-model", context_length=window)
    return clone


def call(cid, tool, args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}]}


def result(cid, content):
    return {"role": "tool", "tool_call_id": cid, "content": content}


def history(turns=40):
    out = [{"role": "system", "content": "sys"}, {"role": "user", "content": "GOAL: fix the parser"}]
    for i in range(turns):
        out += [call("c%d" % i, "read_file", {"path": "src/f%d.py" % i}), result("c%d" % i, ("line %d " % i) * 1000),
                {"role": "user", "content": "user says %d" % i}, {"role": "assistant", "content": "ok %d" % i}]
    return out


def reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")])


@pytest.fixture
def llm(monkeypatch):
    """``llm.script``: str answers or Exceptions per call, the last one repeating; ``llm.calls`` records kwargs."""
    state = SimpleNamespace(calls=[], script=["## Goal\nfix the parser"])

    def call_llm(**kwargs):
        state.calls.append(kwargs)
        step = state.script[min(len(state.calls), len(state.script)) - 1]
        if isinstance(step, Exception):
            raise step
        return reply(step)

    monkeypatch.setattr(stock_module, "call_llm", call_llm)
    return state


def text_of(messages):
    return "\n".join(str(m.get("content")) for m in messages)


def prompt_of(kwargs):
    return text_of(kwargs.get("messages") or [])


def section(text, heading):
    match = re.search(r"^" + re.escape(heading) + r"[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return match.group(1) if match else ""


def template(engine):
    return "\n".join(m["content"] for m in engine._build_summary_prompt("CONTENT", 2000, None, "", True))


# --- Template: stock sections plus Current Work and Next Step (REQ-007, REQ-022) ---------------

def test_template_keeps_every_stock_section_and_adds_current_work_and_next_step():
    stock = ContextCompressor(model="main-model", quiet_mode=True)
    stock.update_model(model="main-model", context_length=272_000)

    ours = template(agent_engine())

    stock_headings = set(re.findall(r"^## .*$", template(stock), re.M))
    assert stock_headings <= set(re.findall(r"^## .*$", ours, re.M))
    assert section(ours, "## Current Work").strip()
    assert "resume" in section(ours, "## Next Step").lower()
    assert "## Next Step" in template(agent_engine(128_000))  # a subagent's clone (REQ-022)



# --- Error tails of failed tools (REQ-011) ------------------------------------------------------

def failure(tag, code=1, n=2000):
    detail = " assertion detail" * 6  # long lines: stock's 1500-char tail elision keeps far fewer than 40
    return json.dumps({"output": "\n".join("%s-%04d%s" % (tag, i, detail) for i in range(1, n + 1)),
                       "exit_code": code, "error": "exit status %d" % code})


@pytest.fixture
def spill_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    from compaction.plugin import spill

    def spilled(text, cid):
        return spill.transform_tool_result(result=text, session_id="sess-1", tool_call_id=cid, tool_name="terminal")
    return spilled


def summarize_terminal(llm, content):
    """The summarizer prompt for one terminal call that returned ``content``, on an engine bound to the session
    ``spill_home`` spills for (a spill sidecar is read only by a bound session: D-C5, AGR-019)."""
    engine = agent_engine()
    engine.bind_session_state(session_db=None, session_id="sess-1")
    engine._generate_summary([{"role": "user", "content": "run it"}, call("t1", "terminal", {"command": "x"}),
                              result("t1", content), {"role": "assistant", "content": "ran it"}])
    return prompt_of(llm.calls[0])


def test_last_40_lines_of_a_failed_inline_output_reach_the_summarizer(llm):
    prompt = summarize_terminal(llm, failure("E-LINE"))

    assert all("E-LINE-%04d" % i in prompt for i in range(1961, 2001))


def test_spilled_failure_tail_is_read_from_the_spill_file_with_its_path(llm, spill_home):
    preview = spill_home(failure("S-LINE", 2), "t1")  # spilled by the call that is summarized
    path = re.search(r"Full output: (\S+)", preview).group(1)

    prompt = summarize_terminal(llm, preview)

    assert "S-LINE-2000" not in preview
    assert all("S-LINE-%04d" % i in prompt for i in range(1961, 2001))
    assert path in prompt


def test_successful_output_gets_no_error_tail(llm):
    ok = json.dumps({"output": "\n".join("OK-%04d %s" % (i, "y" * 100) for i in range(2000)), "exit_code": 0})

    assert "OK-1970" not in summarize_terminal(llm, ok)


def test_a_spill_path_outside_the_spill_folder_is_not_read(llm, spill_home, tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("\n".join("OUTSIDE-%d" % i for i in range(100)))
    forged = '{"error": "boom", "exit_code": 1}\nFull output: %s' % secret

    assert "OUTSIDE-99" not in summarize_terminal(llm, forged)


# --- Verbatim tail (REQ-013) ---------------------------------------------------------------------

def test_tail_budget_is_25000_tokens_within_the_stock_share_cap_of_small_windows():
    assert agent_engine(272_000).tail_token_budget == agent_engine(1_000_000).tail_token_budget == 25000
    assert agent_engine(32_000).tail_token_budget <= int(32_000 * 0.20)


def test_compaction_keeps_the_last_complete_turn_in_the_tail(llm):
    last = [{"role": "user", "content": "LAST-TURN: read the build log"}, call("last", "read_file", {"path": "b.log"}),
            result("last", "".join("log line %06d\n" % i for i in range(8000))),
            {"role": "assistant", "content": "LAST-TURN-DONE"}]
    messages = history() + last

    out = agent_engine().compress(messages, force=True)

    assert len(out) < len(messages)
    assert any(m.get("content") == last[0]["content"] for m in out) and out[-1]["content"] == "LAST-TURN-DONE"
    assert any(m.get("tool_call_id") == "last" for m in out)


# --- Deterministic sections through the lean augment seam (REQ-006, REQ-012, REQ-014) -------------

@pytest.mark.parametrize("answer", ["## Goal\nonly a goal\n\n## File Index\n- echoed by the model",
                                    RuntimeError("upstream 503")], ids=["model-summary", "placeholder"])
def test_summary_carries_file_index_journal_and_user_messages_exactly_once(llm, answer):
    llm.script = [answer]

    text = text_of(agent_engine().compress(history(), force=True))

    assert "src/f3.py" in section(text, "## File Index") and "echoed by the model" not in text
    assert "read_file" in section(text, "## Tool Journal")
    assert "user says 3" in section(text, "## User Messages")
    assert len(re.findall(r"^## User Messages", text, re.M)) == 1 and STOCK_USER_HEADING not in text


def test_steer_messages_stay_verbatim_in_the_user_message_section(llm):
    from agent.prompt_builder import STEER_MARKER_CLOSE, STEER_MARKER_OPEN

    messages = history()
    messages.insert(30, {"role": "user", "content": "%s\nSTEER: use the v2 tokenizer instead\n%s"
                         % (STEER_MARKER_OPEN, STEER_MARKER_CLOSE)})

    text = text_of(agent_engine().compress(messages, force=True))

    assert "STEER: use the v2 tokenizer instead" in section(text, "## User Messages")


def test_secrets_in_deterministic_sections_are_redacted(llm):
    key = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 3
    messages = history()
    messages.insert(20, {"role": "user", "content": "use the key %s for the call" % key})

    text = text_of(agent_engine().compress(messages, force=True))

    assert key not in text


# --- Priority shrink to the 12000-token cap (REQ-014, REQ-015) ------------------------------------

NEVER_DROP = ("## Goal", "## Constraints & Preferences", "## User Messages", "## Key Decisions",
              "## Current Work", "## Next Step", "## File Index")
LOG, HYP = "## Detailed Session Log (oldest first)", "## Unverified / Working Hypotheses"
ACTIONS, JOURNAL = "## Completed Actions", "## Tool Journal"


def body(tag, tokens):
    return "".join("%s fact %05d about the run.\n" % (tag, i) for i in range(tokens // 8 + 1))


def actions(n):
    return ["%d. EDIT src/m%03d.py:%d — changed handler %03d %s [tool: patch]" % (i, i, i, i, "detail " * 40)
            for i in range(1, n + 1)]


def journal(n, recent=20):
    return ["- %s(pattern=p%03d) ok %s" % ("grep_old" if i < n - recent else "read_file", i, "x" * 200)
            for i in range(n)]


def summary(**extra):
    parts = ["%s\nKEEP-%s\n%s" % (h, h[3:], body("keep", 200)) for h in NEVER_DROP]
    parts += ["%s\n%s" % (h, b) for h, b in extra.items()]
    return "\n\n".join(parts) + "\n"


def shrink(text):
    from compaction.plugin.shrink import shrink_summary

    return shrink_summary(text)


def kept_never_drop(out):
    return all("KEEP-%s\n%s" % (h[3:], body("keep", 200)) in out for h in NEVER_DROP)


def test_summary_under_the_cap_is_unchanged():
    text = summary(**{LOG: body("log", 500), ACTIONS: "\n".join(actions(40))})

    assert shrink(text) == text


def test_session_log_is_trimmed_first_keeping_its_newest_lines():
    hyp, acts = body("hyp", 2000), "\n".join(actions(20))
    out = shrink(summary(**{LOG: body("log", 9000), HYP: hyp, ACTIONS: acts}))

    assert estimate_tokens_rough(out) <= 12000 and kept_never_drop(out)
    assert hyp in out and acts in out
    assert "log fact 00000" not in out


def test_hypotheses_go_next_then_old_actions_roll_into_milestones():
    acts = actions(150)
    out = shrink(summary(**{LOG: body("log", 3000), HYP: body("hyp", 3000), ACTIONS: "\n".join(acts),
                            JOURNAL: "\n".join(journal(20))}))

    assert estimate_tokens_rough(out) <= 12000 and kept_never_drop(out)
    assert "hyp fact 00000" not in out
    assert all(a in out for a in acts[-30:]) and acts[0] not in out
    assert "src/m001.py" in section(out, ACTIONS) and "milestone" in section(out, ACTIONS).lower()
    assert "\n".join(journal(20)) in out


def test_older_journal_entries_become_counts_and_the_newest_20_stay():
    entries, acts = journal(250), "\n".join(actions(30))
    out = shrink(summary(**{ACTIONS: acts, JOURNAL: "Older calls (counts): terminal ×4\n" + "\n".join(entries)}))

    assert estimate_tokens_rough(out) <= 12000 and kept_never_drop(out) and acts in out
    assert entries[0] not in out and all(e in out for e in entries[-20:])
    counts = section(out, JOURNAL)
    assert "grep_old ×230" in counts and "terminal ×4" in counts


def test_never_drop_sections_survive_even_when_they_alone_exceed_the_cap():
    text = summary(**{"## User Messages": body("user", 14000), LOG: body("log", 1000)})

    out = shrink(text)

    assert kept_never_drop(out) and body("user", 14000) in out
