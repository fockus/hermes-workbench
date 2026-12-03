"""Hermes's strict redactor runs on whole fields before anything is stored, previewed, quoted or cut
(Astra review round 1, blocker 2).

A secret cut first and redacted afterwards keeps characters from its middle: the redactor shows a
token's head and tail, and the tail of a cut token is the middle of the real one. Each test places a
secret across the cut a path makes and checks that no 4-character window of the secret's middle
survives. Fakes: the summary-model boundary ``call_llm``; ``HERMES_HOME`` is private (conftest).
"""
import json

import cq_contract as cq
import cq_engine_world as world
from cq_int_world import Session, agent_engine, section

import compaction.plugin
from compaction.plugin import spill

KEY = "sk-proj-" + "Ab3dEf6hIj9lMn2pQr5tUv8xYz1bCd4fGh7jKl0n"
MIDDLE = KEY[6:-4]  # what the redactor never shows of a whole KEY


def leaked(text: str) -> list[str]:
    return [MIDDLE[i:i + 4] for i in range(len(MIDDLE) - 3) if MIDDLE[i:i + 4] in text]


def plugin():
    ctx = cq.FakeContext()
    compaction.plugin.register(ctx)
    return ctx


def test_spill_file_and_preview_hold_no_part_of_a_secret_cut_by_the_preview():
    session = Session(plugin(), "red-spill")
    result = "x" * (spill.PREVIEW - 20) + " " + KEY + " " + "y" * 5000 + "\napi_key=" + KEY + "\n"
    session.tool("terminal", {"command": "make"}, result)

    shown = session.messages[-1]["content"]
    stored = cq.spill_path_in(shown, spill.spill_root().parents[1]).read_text()
    assert leaked(shown) == [], "the preview is cut from the redacted text"
    assert leaked(stored) == [] and "y" * 5000 in stored, "the spill file holds the redacted output"


def test_a_failed_spill_write_previews_only_redacted_text():
    folder = spill.spill_root()
    folder.mkdir(parents=True)
    (folder / "red-blocked").write_text("a file where the session folder should be")
    session = Session(plugin(), "red-blocked")
    session.tool("terminal", {"command": "make"}, "x" * (spill.PREVIEW - 20) + " " + KEY + " " + "y" * 5000)

    shown = session.messages[-1]["content"]
    assert "spill warning" in shown and leaked(shown) == []


def compacted_with(rows):
    """Compacts ``world.history`` with ``rows`` placed in its middle; returns (summary text, summary prompts)."""
    messages = world.history()
    messages[2 + 4 * 20:2 + 4 * 20] = rows
    engine = agent_engine(plugin(), "red-s1")
    with cq.fake_llm(world.ok()) as calls:
        out = engine.compress(messages, force=True)
    assert len(out) < len(messages)
    return cq.content_of(out), [cq.prompt_text(call) for call in calls]


def test_an_error_tail_line_cut_at_its_length_cap_keeps_no_part_of_a_secret():
    failing = json.dumps({"output": "a" * 480 + " " + KEY + " " + "b" * 1000, "exit_code": 1})
    _, prompts = compacted_with([cq.tool_call("t1", "terminal", {"command": "make test"}),
                                 cq.tool_result("t1", failing)])

    block = prompts[0].split("Failed tool outputs in the turns above", 1)[1]
    assert "exit_code" in block or "aaaa" in block, "the failed output's tail is in the prompt"
    assert leaked(block) == []


def test_tool_journal_args_cut_to_their_brief_keep_no_part_of_a_secret():
    text, _ = compacted_with([cq.tool_call("t2", "terminal", {"command": "echo " + "z" * 30 + " " + KEY}),
                              cq.tool_result("t2", '{"output": "", "exit_code": 0}')])

    journal = section(text, "## Tool Journal")
    assert "terminal(command=echo zzz" in journal
    assert leaked(journal) == []


def test_a_user_message_shortened_to_a_quote_keeps_no_part_of_a_secret():
    text, _ = compacted_with([{"role": "user", "content": "q" * 140 + " " + KEY + " please"},
                              {"role": "assistant", "content": "noted"},
                              {"role": "user", "content": "w" * 40_001},
                              {"role": "assistant", "content": "ok"}])

    users = section(text, "## User Messages")
    assert "> " + "q" * 140 in users, "the older message is quoted"
    assert leaked(users) == []


OPAQUE = "Zq9xLmP2vR7tYk4wNb8c"  # recognisable only by the field name or line context it comes with


def test_a_credential_known_only_by_its_argument_name_is_redacted_in_the_journal_and_current_work():
    """Astra round 2: the key travels with its value into the redactor, and the derived Current Work (not
    one of the appended blocks) goes through the final pass too."""
    text, _ = compacted_with([cq.tool_call("t3", "http_request", {"url": "https://api.example/v1", "api_key": OPAQUE}),
                              cq.tool_result("t3", '{"status": 200}')])

    assert "http_request(" in section(text, "## Tool Journal")
    assert OPAQUE not in text


def test_a_line_anchored_credential_inside_a_json_output_field_is_redacted_in_the_spill_file():
    session = Session(plugin(), "red-json")
    result = json.dumps({"output": "y" * 5000 + "\napi_key: " + OPAQUE + "\nmore", "exit_code": 0})
    session.tool("terminal", {"command": "env"}, result)

    shown = session.messages[-1]["content"]
    stored = cq.spill_path_in(shown, spill.spill_root().parents[1]).read_text()
    assert OPAQUE not in stored and OPAQUE not in shown and "y" * 5000 in stored


def test_the_probe_transcript_is_redacted_before_its_role_labels():
    from compaction.eval import live

    sent = live.bounded([{"role": "user", "content": "api_key: %s\nplease rotate it" % OPAQUE}])
    assert OPAQUE not in sent and "please rotate it" in sent


def test_a_credential_known_only_by_its_json_key_is_redacted_in_a_decoded_output():
    """judge-C P2: ``spill.redact_fields`` is key-aware. The redactor knows ``Authorization: X`` but not the encoded
    ``"Authorization": "X"``, nor the bare value; the key and value are redacted as a pair."""
    secret = "Hd7" + "Kq2Wm9Xc4Vb8Nz1Lp6Rt3Ys5Gf0Ja7Ue2Io9Pk"
    out = spill.redact_output(json.dumps({"request": {"headers": {"Authorization": secret}}, "status": 401}))

    assert secret[6:-4] not in out and json.loads(out)["status"] == 401


def test_a_credential_keys_container_value_is_redacted_whole_and_other_containers_are_kept():
    """P5 (AGR-028): the whole value of a recognised credential key, whatever its JSON type."""
    secret = "Yt6" + "Rd2Wc8Vn4Bm1Lk7Jh3Gf9Ds5Ap0Zx6Qe2Ur8Io"
    out = json.loads(spill.redact_output(json.dumps(
        {"headers": {"x-api-key": [secret], "accept": ["application/json"]}, "auth": {"api_key": {"v": secret}}})))

    assert isinstance(out["headers"]["x-api-key"], str) and isinstance(out["auth"]["api_key"], str)
    assert secret[6:-4] not in json.dumps(out)
    assert out["headers"]["accept"] == ["application/json"]
