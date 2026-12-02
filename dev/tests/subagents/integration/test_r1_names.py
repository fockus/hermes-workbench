"""Astra review round 1 (track A, messages.py:96 + names.py:79): agent names belong to one profile, board and root
conversation. Independent gateway sessions sharing a board can neither list, steer nor wake each other's agents;
an active name cannot be taken twice in one conversation; ``main`` is reserved; a message is never sent as the
newest unrelated main agent."""

import json

import pytest
from sa_fakes import FakeDelegateRunner
from sa_stock import Main, spawn, stop


@pytest.fixture
def two(boot, monkeypatch, store):
    """Two gateway conversations on one board, each with its own named agent ``alpha``."""
    h = boot()
    a, b = Main("gw-a", store), Main("gw-b", store)
    spawn(h, monkeypatch, a, "Audit the parser module", "sa-a", name="alpha")
    spawn(h, monkeypatch, b, "Audit the lexer module", "sa-b", name="alpha")
    return h, a, b


def _send(h, session, to, text="status?"):
    return json.loads(h.plugin_tools()["send_message"].handler({"to": to, "text": text}, session_id=session))


def test_each_conversation_reaches_only_its_own_agent_of_a_shared_name(two, monkeypatch):
    h, a, b = two
    runner = FakeDelegateRunner(monkeypatch)

    _send(h, "gw-a", "alpha")
    _send(h, "gw-b", "alpha")

    assert [c["subagent_id"] for c in runner.calls] == ["sa-a", "sa-b"]
    assert runner.calls[0]["parent_agent"] is a and runner.calls[1]["parent_agent"] is b


def test_another_conversation_can_neither_list_nor_reach_an_agent(boot, monkeypatch, store):
    h = boot()
    a = Main("gw-a", store)
    spawn(h, monkeypatch, a, "Audit the parser module", "sa-a", name="alpha")
    runner = FakeDelegateRunner(monkeypatch)

    out = _send(h, "gw-b", "alpha")
    rewrite = h.tool("delegate_task", {"action": "steer", "subagent_id": "alpha", "message": "x"}, "gw-b")

    assert "No agent named" in out["error"] and "alpha" not in out["error"].split("Named agents:")[1]
    assert runner.calls == []
    assert (rewrite.modified_args or {}).get("subagent_id") in (None, "alpha")


def test_an_active_name_cannot_be_taken_twice_in_one_conversation(two, monkeypatch):
    h, a, _ = two
    again = h.tool("delegate_task", {"tasks": [{"goal": "Another audit", "name": "alpha"}]}, "gw-a")
    runner = FakeDelegateRunner(monkeypatch)

    _send(h, "gw-a", "alpha")

    assert again.action == "block" and "alpha" in again.message
    assert [c["subagent_id"] for c in runner.calls] == ["sa-a"]


def test_an_idle_name_can_be_given_again_in_its_conversation(two, monkeypatch):
    h, a, _ = two
    stop(h, a, "sa-a")

    again = h.tool("delegate_task", {"tasks": [{"goal": "Another audit", "name": "alpha"}]}, "gw-a")

    assert again.action != "block"


@pytest.mark.parametrize("name", ["main", "Main"])
def test_main_is_reserved(boot, main, name):
    h = boot()

    out = h.tool("delegate_task", {"tasks": [{"goal": "Audit the parser", "name": name}]}, "main")

    assert out.action == "block" and "reserved" in out.message


def test_a_message_is_never_sent_as_the_newest_unrelated_main_agent(boot, monkeypatch, main, store):
    from agent.subagent_lifecycle import bind_subagent_parent

    h = boot()
    spawn(h, monkeypatch, main, "sleep", "sa-sleep", name="sleeper")
    stop(h, main, "sa-sleep")
    h = boot()  # restart: the owner of sleeper is gone
    other = Main("gw-other", store)
    with bind_subagent_parent(other):
        h.turn("gw-other", "hello", turn="t9")
    runner = FakeDelegateRunner(monkeypatch)

    _send(h, "main", "sleeper")

    (call,) = runner.to("sa-sleep")
    assert call["parent_agent"] is not other and call["parent_agent"].session_id == "main"
