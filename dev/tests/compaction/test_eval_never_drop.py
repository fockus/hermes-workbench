"""judge-C P3 and P4 (retention.py): the never-drop gate cannot credit a lost request, and reads the
handoff only from a carrier in exactly one of stock's layouts.

- Live survival counts only user rows; a request surviving as assistant text was still compacted away.
- Permissible omissions come from the engine's own User Messages policy (``sections.QUOTE_LIMIT``), never
  from the count the summary states.
- A cut counts only in the exact form ``quoting.cut`` writes, with this session's recovery pointer.
- A literal handoff quoted in the live part of a carrier row is never read as the summary.

Plain message lists through the real stock carrier helpers; no model involved.
"""
import re

import cq_contract as cq
import pytest

from compaction.eval import probes
from compaction.plugin import quoting, sections

SUMMARY = ("## Goal\nship the parser\n\n## Constraints & Preferences\nno new deps\n\n## Key Decisions\nuse v2\n\n"
           "## Current Work\nsrc/p.py\n\n## Next Step\nrun the tests")
REQUEST = "keep the old API"
SID = "s-nd"


def before(*users):
    rows = [{"role": "user", "content": "fix it"}]
    for i, text in enumerate(users):
        rows += [cq.tool_call("r%d" % i, "terminal", {"command": "ls"}), cq.tool_result("r%d" % i, "ok"),
                 {"role": "user", "content": text}]
    rows += [{"role": "assistant", "content": "looking"}, {"role": "user", "content": "go on"}]
    return probes.Session(rows, SID)


def carried(summary, live=""):
    from agent.context_compressor import _SUMMARY_END_MARKER, ContextCompressor

    return ContextCompressor._with_summary_prefix(summary) + "\n\n" + _SUMMARY_END_MARKER + live


def after(rows, summary, *extra):
    return [rows[0], {"role": "user", "content": carried(summary)}, *extra] + rows[-2:]


def users(*lines):
    return SUMMARY + "\n\n## User Messages\n" + "\n".join(lines)


def kept(rows, out):
    return probes.never_drop_kept([(rows, out)])


def verbatim(*texts):
    return [sections.VERBATIM_LINE] + ["[user message %d]\n%s" % (n, sections.quote_lines(t)) for n, t in enumerate(texts, 1)]


# --- P3: the three reviewer cases each lower never_drop_kept below 1.0 --------------------------------------

def test_a_lone_short_request_replaced_by_an_omission_line_is_lost():
    rows = before(REQUEST)
    omitted = users("1 older message(s), quoted; full text via %s:" % sections._pointer(SID),
                    "(1 earliest not quoted)", sections.VERBATIM_LINE)

    assert kept(rows, after(rows, users(*verbatim(REQUEST)))) == 1.0
    assert kept(rows, after(rows, omitted)) < 1.0, "the policy quotes up to 30 before it omits any"


def test_a_cut_keeping_nothing_or_naming_another_session_is_lost():
    long = "keep the old API for the v1 clients " + "x" * 6000 + " END"
    rows = before(long)
    real = quoting.cut(long, 3000, sections._pointer(SID))
    empty = "\n[message cut to its first 0 and last 0 of %d characters; full text via elsewhere]\n" % len(long)
    other = quoting.cut(long, 3000, sections._pointer("another-session"))

    assert kept(rows, after(rows, users(*verbatim(real)))) == 1.0
    assert kept(rows, after(rows, users(*verbatim(empty)))) < 1.0
    assert kept(rows, after(rows, users(*verbatim(other)))) < 1.0


def test_a_request_surviving_only_as_assistant_text_was_still_compacted_away():
    rows = before(REQUEST)
    echoed = {"role": "assistant", "content": REQUEST}

    assert kept(rows, after(rows, users(*verbatim()), echoed)) < 1.0


# --- what the engine writes still passes ----------------------------------------------------------------------

def rendered(texts):
    """The User Messages section the engine writes for ``texts`` (its own budget)."""
    return sections.render_user_messages([{"role": "user", "content": t} for t in texts], SID)


LONG = ["request %02d: %s" % (i, "y" * 1000) for i in range(40)] + ["latest " + "z" * 60_000]  # a cut, quotes, omissions


def test_the_engine_rendered_section_passes_with_cuts_quotes_and_omissions():
    rows = before(*LONG)
    section = rendered(LONG)

    assert "earliest not quoted" in section and "[message cut to" in section
    assert kept(rows, after(rows, SUMMARY + "\n\n" + section)) == 1.0


def test_omissions_beyond_the_policy_are_lost_even_when_the_summary_claims_them():
    rows = before(*LONG)
    section = rendered(LONG)
    unquoted = int(re.search(r"\((\d+) earliest not quoted\)", section).group(1))
    claimed = section.replace("(%d earliest" % unquoted, "(%d earliest" % (unquoted + 2))
    for line in [line for line in section.splitlines() if line.startswith("> ")][:2]:
        claimed = claimed.replace("\n%s\n" % line, "\n", 1)  # the two oldest quotes, now "not quoted"

    assert kept(rows, after(rows, SUMMARY + "\n\n" + section)) == 1.0
    assert kept(rows, after(rows, SUMMARY + "\n\n" + claimed)) < 1.0


def test_the_omission_allowance_comes_from_the_source_not_from_what_the_candidate_kept():
    """P5 (AGR-028): the engine keeps 31 short requests verbatim; quoting only the last 30 and omitting the
    first is a loss, although 31 - 0 verbatim - 30 quotes would allow one omission."""
    texts = ["short request %02d" % i for i in range(31)]
    rows = before(*texts)
    candidate = users("30 older message(s), quoted; full text via %s:" % sections._pointer(SID),
                      "(1 earliest not quoted)", *["> " + sections._quote(t) for t in texts[1:]], sections.VERBATIM_LINE)

    assert kept(rows, after(rows, SUMMARY + "\n\n" + rendered(texts))) == 1.0
    assert kept(rows, after(rows, candidate)) < 1.0


def test_one_kept_block_or_live_row_answers_for_one_occurrence_only():
    """P5 (AGR-028): source occurrences are matched in order, each match used once."""
    twice = before(REQUEST, REQUEST)
    assert kept(twice, after(twice, users(*verbatim(REQUEST, REQUEST)))) == 1.0
    assert kept(twice, after(twice, users(*verbatim(REQUEST)))) < 1.0

    rows = before(REQUEST, "other ask")
    live = {"role": "user", "content": REQUEST}  # a later repeat of the request survives as a live row
    out = [rows[0], {"role": "user", "content": carried(users(*verbatim("other ask")))}, live] + rows[-2:]
    assert kept(rows, out) < 1.0, "the live repeat does not answer for the compacted first occurrence"


# --- P4: carrier layout validated on the raw row ---------------------------------------------------------------

def literal_handoff():
    """A full handoff as a user might paste it, behind the merge delimiter."""
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER

    return "\n\n%s\n\n%s" % (_MERGED_SUMMARY_DELIMITER, carried(users(*verbatim(REQUEST))))


@pytest.mark.parametrize("layout", ["leading", "merged"])
def test_a_literal_handoff_in_the_live_part_is_never_read_as_the_summary(layout):
    from agent.context_compressor import _MERGED_PRIOR_CONTEXT_HEADER, _MERGED_SUMMARY_DELIMITER

    rows = before(REQUEST)
    real = users(*verbatim()).replace("\n\n## Next Step\nrun the tests", "")
    if layout == "leading":  # the summary leads; the live request follows its end marker
        text = carried(real, "\n\nplease continue" + literal_handoff())
    else:  # the old tail row first, then the delimiter and the summary
        text = "%s\nplease continue%s\n\n%s\n\n%s" % (_MERGED_PRIOR_CONTEXT_HEADER, literal_handoff(),
                                                    _MERGED_SUMMARY_DELIMITER, carried(real))
    out = [rows[0], {"role": "user", "content": text}] + rows[-2:]

    assert kept(rows, out) < 1.0


@pytest.mark.parametrize("layout", ["leading", "merged"])
def test_each_layout_reads_its_own_summary_beside_a_quoted_handoff_without_a_delimiter(layout):
    from agent.context_compressor import _MERGED_PRIOR_CONTEXT_HEADER, _MERGED_SUMMARY_DELIMITER

    rows = before(REQUEST)
    real, quoted = users(*verbatim(REQUEST)), "\n\nI pasted this: " + carried(SUMMARY)
    text = (carried(real, quoted) if layout == "leading" else "%s\nplease continue%s\n\n%s\n\n%s" % (
        _MERGED_PRIOR_CONTEXT_HEADER, quoted, _MERGED_SUMMARY_DELIMITER, carried(real)))
    out = [rows[0], {"role": "user", "content": text}] + rows[-2:]

    assert kept(rows, out) == 1.0
