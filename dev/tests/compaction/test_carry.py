"""Deterministic sections carried across repeated compactions (REQ-012, REQ-014; orchestrator fix,
wave-1 dispatch 3).

Each compaction builds the File Index, Tool Journal and User Messages from the turns it compacts;
the previous summary's own sections are merged in, so earlier regions survive. Runs against the
installed Hermes ``ContextCompressor``; the only fake is the summary-model boundary ``call_llm``.
"""
from types import SimpleNamespace

import cq_contract as cq
import cq_engine_world as world
import pytest

import compaction.plugin

SECRET = "sk-proj-" + "Q9w8E7r6T5y4U3i2" * 3


def engine():
    agent, violations = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    assert not violations
    return agent


def turns(tag, n, start=0):
    out = []
    for i in range(start, start + n):
        cid = "%s%d" % (tag, i)
        out += [{"role": "user", "content": "%s says %d" % (tag, i)},
                cq.tool_call(cid, "read_file", {"path": "src/%s%d.py" % (tag, i)}),
                cq.tool_result(cid, ("line %d " % i * 2000)[:8000]), {"role": "assistant", "content": "ok %d" % i}]
    return out


@pytest.mark.parametrize("responder", [world.ok(), world.failing], ids=["model-summary", "placeholder"])
def test_second_compaction_keeps_the_first_regions_files_journal_and_user_messages(responder):
    agent = engine()
    with cq.fake_llm(responder):
        first = agent.compress([{"role": "system", "content": "sys"}] + turns("f", 40), force=True)
        text = cq.content_of(agent.compress(first + turns("g", 40), force=True))

    files, users = world.section(text, "## File Index"), world.section(text, "## User Messages")
    assert "src/f3.py" in files and "src/g3.py" in files
    assert "f says 3" in users and "g says 3" in users
    journal = world.section(text, "## Tool Journal")
    assert "read_file ×" in journal and "src/g3.py" not in journal
    assert len([line for line in journal.splitlines() if line.startswith("- ")]) == 20


def augmented(previous, new_turns, summary="## Goal\nfix the parser"):
    agent = engine()
    agent._previous_summary = previous
    return agent._augment_summary_lean(summary, new_turns)


PREVIOUS = """## Goal
fix the parser

## File Index
- src/a.py — read; exists; last touch turn 3
- src/keep.py — created; exists; last touch turn 4

## Tool Journal
Older calls (counts): grep ×5
%s

## User Messages
1 older message(s), quoted; full text via session_search(query='<keywords>', session_id='s1'):
> the very first ask
Verbatim, oldest first:
[user message 2]
earlier ask with key %s
[user message 3]
repeat this please
""" % ("\n".join("- read_file(path=src/p%02d.py) ok" % i for i in range(15)), SECRET)


def test_newer_file_entry_wins_and_older_ones_stay():
    rm = [{"role": "user", "content": "drop it"}, cq.tool_call("x", "terminal", {"command": "rm src/a.py"}),
          cq.tool_result("x", '{"output": "", "exit_code": 0}')]

    files = world.section(augmented(PREVIOUS, rm), "## File Index")

    assert files.count("src/a.py") == 1 and "src/a.py — read, deleted; deleted" in files
    assert "src/keep.py — created; exists" in files


def test_journal_counts_add_up_and_only_the_newest_20_stay_in_detail():
    journal = world.section(augmented(PREVIOUS, turns("n", 10)), "## Tool Journal")

    assert "grep ×5" in journal and "read_file ×5" in journal
    assert "src/p04.py" not in journal and "src/p05.py" in journal and "src/n9.py" in journal
    assert len([line for line in journal.splitlines() if line.startswith("- ")]) == 20


def test_user_messages_merge_deduplicated_redacted_and_within_the_budget():
    big = ["%d:%s" % (i, "w" * 15000) for i in range(3)]
    new = [{"role": "user", "content": t} for t in big[:2] + ["repeat this please"] + big[2:]]

    users = world.section(augmented(PREVIOUS, new), "## User Messages")

    assert users.count("repeat this please") == 1 and users.index("repeat this please") > users.index("Verbatim")
    assert SECRET not in users and "> earlier ask with key" in users and "> the very first ask" in users
    assert all(t in users for t in big[1:]) and big[0] not in users and "> 0:www" in users


def test_milestones_carried_from_earlier_summaries_merge_oldest_first_under_the_cap():
    from agent.model_metadata import estimate_tokens_rough

    from compaction.plugin import shrink

    older = "".join("- Milestone (actions %d–%d): %s\n" % (i * 10 + 1, i * 10 + 10, "; ".join(
        "handled pkg/m%d.py and verified it" % j for j in range(10))) for i in range(60))
    recent = "".join("%d. handled pkg/r%d.py\n" % (k, k) for k in range(601, 661))
    text = "## Goal\nport\n## Next Step\nrun the tests\n## Completed Actions\n" + older + recent

    out = shrink.shrink_summary(text, cap_tokens=4000)

    assert estimate_tokens_rough(out) <= 4000
    assert "- Milestone (actions 1–" in out and "## Next Step\nrun the tests" in out
    assert all("%d. handled pkg/r%d.py" % (k, k) in out for k in range(631, 661)), "the last 30 stay whole"
    newest = "- Milestone (actions 621–630): " + "; ".join("handled pkg/r%d.py" % k for k in range(621, 631))
    assert newest in out, "the newest milestones stay whole"


def test_a_failed_output_pruned_before_the_compaction_still_reaches_the_summarizer_and_journal():
    import json

    agent = engine()
    failing = json.dumps({"output": "\n".join("PRUNED-ERR-%03d" % i for i in range(120)), "exit_code": 1})
    history = ([{"role": "system", "content": "sys"}] + turns("a", 3)
               + [cq.tool_call("bad", "terminal", {"command": "pytest -x"}), cq.tool_result("bad", failing)]
               + turns("b", 15))
    pruned, count = agent._prune_old_tool_results(history, protect_tail_count=6)  # stock's proactive prune
    assert count and "PRUNED-ERR-119" not in cq.content_of(pruned)

    with cq.fake_llm(world.ok()) as calls:
        text = cq.content_of(agent.compress(pruned, force=True))

    assert all("PRUNED-ERR-%03d" % i in cq.prompt_text(calls[0]) for i in range(80, 120)), "the last 40 lines"
    assert "terminal(command=pytest -x) error" in world.section(text, "## Tool Journal")


def test_a_call_whose_row_carried_the_previous_summary_stays_in_the_journal():
    import json

    agent = engine()
    failing = json.dumps({"output": "\n".join("CARRIED-ERR-%03d" % i for i in range(60)), "exit_code": 1})
    carrier = cq.tool_call("bad", "terminal", {"command": "pytest -x"})
    # Stock folds a summary into the first tail row when no standalone role alternates; the next
    # compaction strips that row from its window, tool calls and all.
    agent._merge_summary_into_tail_row(carrier, "## Goal\nport the parser", "assistant", False)
    history = ([{"role": "system", "content": "sys"}] + turns("a", 3) + [carrier, cq.tool_result("bad", failing)]
               + turns("b", 15))

    with cq.fake_llm(world.ok()):
        text = cq.content_of(agent.compress(history, force=True))

    assert "terminal(command=pytest -x) error" in world.section(text, "## Tool Journal")


PASTED_SPEC = ("Please implement this spec exactly.\n## Design\nUse a recursive descent parser.\n\n"
               "## Acceptance\nALL-TESTS-GREEN-MARKER\n## Tool Journal\n- not_a_call(x) ok\n"
               "## Detailed Session Log\nthis heading is part of my pasted doc\n[user message 9]\nend of spec")


def quoted(text):
    return "\n".join("> " + line if line else ">" for line in text.split("\n"))


def test_a_pasted_markdown_spec_survives_two_compactions_verbatim():
    from compaction.plugin import carry

    agent = engine()
    first_turns = turns("f", 40)
    first_turns[20]["content"] = PASTED_SPEC  # the user row of turn 5
    with cq.fake_llm(world.ok()):
        first = agent.compress([{"role": "system", "content": "sys"}] + first_turns, force=True)
        first_summary = agent._previous_summary
        second = agent.compress(first + turns("g", 40), force=True)

    assert "ALL-TESTS-GREEN-MARKER" in cq.content_of(second), "the marker survives the second compaction"
    for out in (first, second):
        users = world.section(cq.content_of(out), "## User Messages")
        assert quoted(PASTED_SPEC) in users, "the pasted spec is quoted whole in the User Messages section"
    assert PASTED_SPEC in carry.earlier_users(first_summary).texts, "and read back verbatim"
    journal = world.section(cq.content_of(second), "## Tool Journal")
    assert "not_a_call" not in journal and len([ln for ln in journal.splitlines() if ln.startswith("- ")]) == 20
