"""judge-C G4: the deterministic sections redact tool arguments with the key-aware decoded redactor (P2), and
escape Hermes's carrier delimiters in every deterministic field (Tool Journal arguments, file paths,
Current Work), so a literal marker cannot end the summary early and survives a second compaction.
Plain message lists and the real stock carrier helpers; no model involved.
"""
import cq_contract as cq
from agent.context_compressor import _SUMMARY_END_MARKER, ContextCompressor

from compaction.plugin import carry, resume, sections

SECRETS = ("Hd7" + "Kq2Wm9Xc4Vb8Nz1Lp6Rt3Ys5Gf0Ja7Ue2Io9Pk", "Wc5" + "Rt8Yu1Io4Pa7Sd0Fg3Hj6Kl9Zx2Cv5Bn8Mq1Lw")
MARKED = "docs/%s.md" % _SUMMARY_END_MARKER


def turns(*calls):
    out = [{"role": "user", "content": "go"}]
    for i, (tool, args) in enumerate(calls):
        out += [cq.tool_call("g%d" % i, tool, args), cq.tool_result("g%d" % i, "{}")]
    return out


def test_tool_arguments_are_redacted_by_their_outer_key_and_by_a_first_line_inside_content():
    history = turns(("http_request", {"url": "https://api.example/v1", "headers": {"Authorization": SECRETS[0]}}),
                    ("write_file", {"path": ".env", "content": "token: %s\nmode=prod" % SECRETS[1]}))
    journal = sections.render_tool_journal(*sections.build_tool_journal(history))
    work = resume.ensure("## Goal\nship", history)

    for secret in SECRETS:
        assert secret[6:-4][:8] not in journal and secret[6:-4][:8] not in work


def test_a_carrier_marker_in_a_path_or_argument_never_ends_the_summary():
    history = turns(("write_file", {"path": MARKED, "content": "x"}))
    summary = "\n\n".join([resume.ensure("## Goal\nship", history),
                           sections.render_file_index(sections.build_file_index(history)),
                           sections.render_tool_journal(*sections.build_tool_journal(history)),
                           "## User Messages\n> go"])

    assert summary.count(_SUMMARY_END_MARKER) == 0
    carried = ContextCompressor._strip_summary_prefix(ContextCompressor._with_summary_prefix(summary))
    assert "## User Messages" in carried and "## Tool Journal" in carried


def test_a_marked_path_survives_a_second_compaction_as_one_entry():
    first = turns(("write_file", {"path": MARKED, "content": "x"}))
    previous = sections.render_file_index(sections.build_file_index(first)) + "\n\n## User Messages\n> go"
    again = turns(("patch", {"path": MARKED, "old_string": "x", "new_string": "y"}))

    merged = carry.file_index(previous, sections.build_file_index(again))

    assert merged.count("\n- ") == 1 and _SUMMARY_END_MARKER not in merged
    entry = carry.FILE_LINE.match(merged.splitlines()[1])
    assert carry.entry_path(entry) == MARKED and entry.group(2) == "created, edited"
