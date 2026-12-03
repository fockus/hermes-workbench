"""hermes-recall ``POST /v1/changes``: the redacted new texts of a profile since the caller's marks."""

import time

from rc_world import add_session, msg, write
from test_server import call, serve

SECRET = "sk-proj-abcdef1234567890abcdef1234567890XYZ"


def _ask(srv, marks=None, settled=None, **kw):
    body = {"profile": "default", "marks": marks or {}, "settled_before": time.time() + 60 if settled is None else settled, **kw}
    code, answer = call(srv, "POST", "/v1/changes", body)
    assert code == 200, answer
    return answer


def _marks(answer):
    return {s["ref"]: s["mark"] for s in answer["sources"]}


def test_new_texts_come_once_redacted_with_their_origin(recall_home):
    add_session(recall_home, "s1", [msg("user", "the key is %s" % SECRET), msg("assistant", "stored")])
    note = write(recall_home / ".memory-bank" / "a.md", "# A\nfirst\n")
    with serve(recall_home) as srv:
        first = _ask(srv)
        by = {s["ref"]: s for s in first["sources"]}
        assert set(by) == {"s1", str(note)} and first["more"] is False and first["sessions"] == ["s1"]
        assert by["s1"]["origin"] == "cli" and [m["role"] for m in by["s1"]["messages"]] == ["user", "assistant"]
        assert SECRET not in str(first) and "stored" in str(first)

        assert _ask(srv, _marks(first))["sources"] == []

        write(note, "# A\nsecond\n")
        (changed,) = _ask(srv, _marks(first))["sources"]
        assert changed["ref"] == str(note) and "second" in changed["messages"][0]["text"]


def test_a_continued_session_gives_only_the_new_turn(recall_home):
    from hermes_state import SessionDB

    add_session(recall_home, "s1", [msg("user", "first question"), msg("assistant", "first answer")], ended=False)
    with serve(recall_home) as srv:
        marks = _marks(_ask(srv))
        time.sleep(0.02)
        db = SessionDB(db_path=recall_home / "state.db")
        db.append_message("s1", "user", "second question")
        db.append_message("s1", "assistant", "second answer")
        db.close()

        (session,) = _ask(srv, marks)["sources"]

    assert [m["text"] for m in session["messages"]] == ["second question", "second answer"]


def test_an_active_session_waits_and_the_limit_leaves_the_rest_for_later(recall_home):
    add_session(recall_home, "s1", [msg("user", "a" * 100)])
    add_session(recall_home, "s2", [msg("user", "b" * 100)])
    with serve(recall_home) as srv:
        assert _ask(srv, settled=time.time() - 3600)["sources"] == []
        first = _ask(srv, limit=150)
        assert [s["ref"] for s in first["sources"]] == ["s1"] and first["more"] is True
        assert [s["ref"] for s in _ask(srv, _marks(first), limit=150)["sources"]] == ["s2"]


def test_a_missing_state_db_is_not_an_empty_list_of_sessions(recall_home):
    write(recall_home / ".memory-bank" / "a.md", "# A\nfirst\n")
    with serve(recall_home) as srv:
        assert _ask(srv)["sessions"] is None


def test_malformed_requests_are_refused(recall_home):
    with serve(recall_home) as srv:
        for body in ({"profile": "default"}, {"profile": "default", "settled_before": 1, "marks": []},
                     {"profile": "nobody", "settled_before": 1}, {"profile": "default", "settled_before": 1, "limit": 0}):
            assert call(srv, "POST", "/v1/changes", body)[0] == 400
