"""Astra review round 2 (track A, names.py:159, names.py:248, __init__.py:145, kanban_store.py:39): a name is
claimed atomically, a sender is labelled only by a name bound to it, recovery notices reach only the owning
conversation, and a main session's rotation keeps its conversation root."""

import json

from sa_fakes import FakeDelegateRunner
from sa_phase1 import kanban_rows

GOAL = "Review the parser module and report every defect you find in detail"


def test_two_starts_that_both_saw_a_free_name_never_overwrite_the_first_claim(boot, monkeypatch):
    h = boot()
    from subagents.names import Names  # the loaded plugin's class (boot imports it afresh)

    with monkeypatch.context() as m:
        m.setattr(Names, "resolve", lambda self, name, root: None)  # both checks ran before either claim
        h.spawn("main", GOAL, "sa-0-aaaa0001", name="dup")
        h.spawn("main", GOAL + " too", "sa-0-aaaa0002", name="dup")
    FakeDelegateRunner(monkeypatch)

    assert [r for r in kanban_rows("names") if r[0] == "dup"] == [("dup", "sa-0-aaaa0001", "running")]
    reply = json.loads(h.plugin_tools()["send_message"].handler({"to": "main", "text": "hi"},
                                                                 session_id="child-sa-0-aaaa0002"))
    assert reply["via"] == "inject" and 'agent "sa-0-aaaa0002"' in h.cli.injected()[-1]


# major names.py:248 — recovery notices reach only the owning conversation; every board is reconciled

def _left_running(boot, name, sid):
    h = boot()
    h.spawn("main-a", GOAL, sid, name=name)  # never stopped: the process restarts under it
    return boot()


def test_a_gateway_chat_after_a_restart_never_sees_another_conversations_agents(boot):
    h = _left_running(boot, "alpha", "sa-0-dddd0001")

    h.fire("on_session_start", session_id="chat-b", platform="telegram")

    assert "alpha" not in h.turn("chat-b", "hello", "t1") and "alpha" in h.turn("main-a", "hello", "t1")


def test_a_board_selected_after_the_first_check_is_reconciled_too(boot, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board-two.db"))
    h = _left_running(boot, "beta", "sa-0-dddd0002")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board-one.db"))
    h.fire("on_session_start", session_id="main-a", platform="cli")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board-two.db"))

    h.fire("on_session_start", session_id="main-a", platform="cli")

    assert ("beta", "sa-0-dddd0002", "lost") in kanban_rows("names")


# major __init__.py:145 — a main session's rotation keeps its conversation root, across a restart too

def test_a_rotated_main_session_keeps_its_agents_names_after_a_restart(boot, monkeypatch):
    h = boot()
    h.spawn("m1", GOAL, "sa-0-eeee0001", name="alpha")
    h.fire("post_compaction", session_id="m2", old_session_id="m1")
    runner = FakeDelegateRunner(monkeypatch)
    send = h.plugin_tools()["send_message"].handler
    first = json.loads(send({"to": "alpha", "text": "status?"}, session_id="m2"))

    h = boot()
    second = json.loads(h.plugin_tools()["send_message"].handler({"to": "alpha", "text": "again"}, session_id="m2"))

    assert first.get("subagent_id") == "sa-0-eeee0001" and second.get("subagent_id") == "sa-0-eeee0001", (first, second)
    assert len(runner.to("sa-0-eeee0001")) >= 1
