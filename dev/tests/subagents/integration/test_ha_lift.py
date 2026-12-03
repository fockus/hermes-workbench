"""The main agent's "do it yourself" lift under the trusted-workstation posture (AGR-022; REQ-003): a turn typed on the
classic CLI or the TUI lifts for that turn only; gateway and desktop turns never lift."""

import pytest
from sa_stock import EDIT


def _llm(h, text, turn="t1", platform="cli", sender=""):
    h.fire("pre_llm_call", session_id="main", user_message=text, turn_id=turn,
           conversation_history=[{"role": "user", "content": text}], is_first_turn=False, model="m",
           platform=platform, sender_id=sender)


@pytest.mark.parametrize("platform", ["cli", "tui"])
def test_typed_text_on_the_cli_or_tui_lifts_for_its_turn_only(boot, platform):
    h = boot()
    _llm(h, "do it yourself: fix the README", platform=platform)

    assert [h.tool("write_file", EDIT, "main", t).action for t in ("t1", "t2")] == [None, "block"]


def test_a_desktop_turn_never_lifts(boot):
    h = boot()
    _llm(h, "do it yourself: fix the README", platform="desktop")

    assert h.tool("write_file", EDIT, "main", "t1").action == "block"


def test_a_local_uid_owner_on_the_cli_lifts_for_its_turn_only(boot):
    h = boot()
    _llm(h, "do it yourself: fix the README", sender="uid:502")  # stock: sender_id=agent._user_id (local owner)

    assert [h.tool("write_file", EDIT, "main", t).action for t in ("t1", "t2")] == [None, "block"]
