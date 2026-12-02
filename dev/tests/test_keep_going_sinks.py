"""judge-C KG4 (watchdog on): one sanitized stop report for every sink. A tool result is redacted as decoded
JSON, field by field with its key, before it is excerpted; a todo revision is used only when it is an int or
a short token. Every sink is captured: the stored record, the posted report, the tool-call veto, the next
turn's veto (a failed post) and the kanban block.

The plugin runs on the shared host (``kg_host``); fakes: the clock, ``HERMES_HOME``, the kanban tool seam.
"""
import json

import pytest

import kg_host
from kg_host import fail_repeatedly, turn

env = kg_host.env  # the shared fixture

SECRET = "Hd7" + "Kq2Wm9Xc4Vb8Nz1Lp6Rt3Ys5Gf0Ja7Ue2Io9Pk"
MIDDLE = SECRET[6:-4]


def sinks(env, host, kanban):
    stored = "".join(p.read_text() for p in (env.home / "keep-going").glob("*.json"))
    vetoes = host.fire("pre_tool_call", tool_name="terminal", args={}, session_id="s1")
    later = turn(host, "what happened?")
    return {"stored": stored, "posted": "".join(host.posted), "veto": json.dumps(vetoes),
            "next turn": json.dumps(later), "kanban": json.dumps(kanban)}


def stopped_with(env, monkeypatch, result=None, revision=None):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t-42")
    host = env.start(post_ok=False)
    kanban = []
    monkeypatch.setattr(host.module, "_dispatch_tool", lambda name, args: kanban.append(args) or "{}")
    turn(host, "fix the parser")
    if revision is not None:
        todo = {"todos": [{"id": "1", "content": "x", "status": "in_progress"}], "revision": revision}
        host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1", result=json.dumps(todo))
    if result is not None:
        host.fire("post_tool_call", tool_name="http_request", args={}, session_id="s1", result=result)
    fail_repeatedly(host, 9)
    assert kanban, "the task was stopped and its kanban card blocked"
    return host, kanban


def test_a_credential_known_only_by_its_json_key_reaches_no_sink(env, monkeypatch):
    result = json.dumps({"request": {"headers": {"Authorization": SECRET}}, "status": 401})
    host, kanban = stopped_with(env, monkeypatch, result=result)

    found = {name: MIDDLE in text for name, text in sinks(env, host, kanban).items()}
    assert found == dict.fromkeys(found, False)


@pytest.mark.parametrize("revision", ["token: %s" % SECRET, "r" * 500 + SECRET], ids=["credential", "oversized"])
def test_a_revision_that_is_not_an_int_or_short_token_reaches_no_sink(env, monkeypatch, revision):
    host, kanban = stopped_with(env, monkeypatch, revision=revision)

    found = {name: MIDDLE in text for name, text in sinks(env, host, kanban).items()}
    assert found == dict.fromkeys(found, False)
