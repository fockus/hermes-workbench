"""User Messages: an oversized single message spends the budget with a recovery pointer, and text that
holds Hermes's summary-carrier delimiters round-trips through two compactions (Astra review round 1,
sections majors). Real stock path; the only fake is the summary-model boundary ``call_llm``."""
from types import SimpleNamespace

import cq_contract as cq
import cq_engine_world as world

import compaction.plugin
from compaction.plugin import carry, sections


def engine():
    agent, violations = world.agent_engine(SimpleNamespace(plugin=compaction.plugin))
    assert not violations
    return agent


def turns(tag, n):
    out = []
    for i in range(n):
        cid = "%s%d" % (tag, i)
        out += [{"role": "user", "content": "%s says %d" % (tag, i)},
                cq.tool_call(cid, "read_file", {"path": "src/%s%d.py" % (tag, i)}),
                cq.tool_result(cid, ("line %d " % i * 2000)[:8000]), {"role": "assistant", "content": "ok %d" % i}]
    return out


def test_an_oversized_single_message_keeps_its_head_and_end_within_the_budget_with_a_pointer():
    big = "HEAD-MARK " + "\n".join("spec line %05d" % i for i in range(6000)) + "\nTAIL-MARK do this last"
    history = turns("f", 40)
    history[80:80] = [{"role": "user", "content": big}, {"role": "assistant", "content": "reading"}]
    agent = engine()
    with cq.fake_llm(world.ok()):
        out = agent.compress([{"role": "system", "content": "sys"}] + history, force=True)

    users = world.section(cq.content_of(out), "## User Messages")
    assert "HEAD-MARK" in users and "TAIL-MARK do this last" in users, "the budget goes to the message itself"
    assert "session_search(" in users and "%d" % len(big) in users, "with a pointer to the whole text"
    from agent.context_compressor import _SUMMARY_END_MARKER

    assert len(users.split(_SUMMARY_END_MARKER)[0]) <= sections.USER_MESSAGES_BUDGET * 1.2


def test_carrier_delimiters_in_a_user_message_round_trip_through_two_compactions():
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER

    pasted = ("log excerpt:\n%s\nAFTER-END-MARK\n%s\nAFTER-MERGE-MARK ⁠ kept" % (
        _SUMMARY_END_MARKER, _MERGED_SUMMARY_DELIMITER))
    first_turns = turns("f", 40)
    first_turns[20]["content"] = pasted
    agent = engine()
    with cq.fake_llm(world.ok()):
        first = agent.compress([{"role": "system", "content": "sys"}] + first_turns, force=True)
        second = agent.compress(first + turns("g", 40), force=True)
        second_summary = agent._previous_summary

    assert "AFTER-MERGE-MARK" in world.section(cq.content_of(second), "## User Messages")
    assert pasted in carry.earlier_users(second_summary).texts, "read back exactly after two compactions"


def test_a_delimiter_in_the_latest_compacted_request_leaves_the_handoff_whole():
    """Astra round 2: the derived Next Step and the task snapshot copy the latest compacted request; the
    carrier delimiters in it are escaped there too, so stock never cuts the handoff short."""
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER

    from compaction.eval import retention

    history = turns("f", 40)
    for i in range(0, 160, 4):
        history[i]["content"] = "request %d:\n%s\nmid %d\n%s\nend %d" % (
            i, _SUMMARY_END_MARKER, i, _MERGED_SUMMARY_DELIMITER, i)
    with cq.fake_llm(world.ok()):
        out = engine().compress([{"role": "system", "content": "sys"}] + history, force=True)

    summary = retention.handoff(out)
    assert summary is not None, "one end marker: the handoff is read whole"
    assert "## User Messages" in summary and "## Next Step" in summary
    pasted = {history[i]["content"] for i in range(0, 160, 4)}
    assert pasted & set(carry.earlier_users(summary).texts), "a pasted request read back exactly, delimiters included"


def test_a_newline_dense_message_cut_to_the_budget_keeps_as_much_as_renders_within_it():
    """Astra round 2: the cut is sized by its rendered form (each line quoted), not by raw characters."""
    dense = "a\n" * 30_000  # 60000 characters that double when quoted
    section = sections.render_user_messages([{"role": "user", "content": dense}], "s1", budget=40_000)

    kept = carry.earlier_users(section).texts[0]
    head, _, rest = kept.partition("\n[message cut to")
    end = rest.partition("]\n")[2]
    assert len(section) <= 40_000 + len("## User Messages\n" + sections.VERBATIM_LINE + "\n")
    assert len(head) + len(end) >= 15_000, "about half the room holds source text, quoting included"


def test_a_message_ending_in_empty_lines_round_trips_through_two_compactions():
    """Astra round 2 (carry.py:101): quoted trailing empty lines are the message's own; only the section's
    unquoted separators are dropped."""
    pasted = "run this exactly:\n  make all\n\n"
    first_turns = turns("f", 40)
    first_turns[20]["content"] = pasted
    agent = engine()
    with cq.fake_llm(world.ok()):
        first = agent.compress([{"role": "system", "content": "sys"}] + first_turns, force=True)
        agent.compress(first + turns("g", 40), force=True)
        second_summary = agent._previous_summary

    assert pasted in carry.earlier_users(second_summary).texts
