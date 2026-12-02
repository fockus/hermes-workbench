"""AGR-031: the gate skips every source session in which a secret may hide, before any model call.

A session's decoded content (user and assistant text, list-of-parts content, tool arguments and outputs,
JSON inside their strings) is scanned with stock ``agent.redact`` (anything it would mask counts) and a
credential-shape check. A session with a hit is skipped and logged by id and count, never by value; too few
clean sessions refuse the run with exit 2 before any model call. Real ``state.db`` in a temp dir; the model
boundaries are fakes (``call_llm``, the pinned judge client).
"""
import json
import logging

import cq_contract as cq
import pytest
from cq_eval_world import applied_config, judged, model

from compaction.eval import run, scan

KEY = "Yt6" + "Rd2Wc8Vn4Bm1Lk7Jh3Gf9Ds5Ap0Zx6Qe2Ur8Io"


def tool(call_id, name, args, output):
    return [cq.tool_call(call_id, name, args), {"role": "tool", "tool_call_id": call_id, "content": output}]


CLEAN = [{"role": "user", "content": "GOAL: port the parser"}] + tool(
    "a", "terminal", {"command": "pytest -q"}, json.dumps({"output": "3 passed\ncommit 4f2a9c1e0b7d", "exit_code": 0})) + [
    {"role": "assistant", "content": "All green; next I refactor src/parser.py."}]

SECRET_SESSIONS = {
    "a JSON key inside stdout": CLEAN + tool("b", "terminal", {"command": "curl -s api/headers"}, json.dumps(
        {"output": json.dumps({"headers": {"x-api-key": [KEY]}}) + "\n", "exit_code": 0})),
    "a list-of-parts part": CLEAN + [{"role": "user", "content": [
        {"type": "text", "text": "use this one:"}, {"type": "text", "text": "export TOKEN=%s" % KEY}]}],
    "a numeric password": CLEAN + tool("c", "read_file", {"path": "db.json"}, json.dumps({"password": 48213977})),
    "a PEM block in arguments": CLEAN + tool("d", "write_file", {"path": "k.pem", "content": (
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----\n")}, "{}"),
}


@pytest.mark.parametrize("messages", list(SECRET_SESSIONS.values()), ids=list(SECRET_SESSIONS))
def test_a_session_holding_a_possible_secret_has_hits(messages):
    assert scan.hits(messages) >= 1


def test_a_clean_session_has_no_hit():
    assert scan.hits(CLEAN) == 0


def write_db(path, secret_sessions):
    """10 long sessions (secrets planted in ``secret_sessions``) and 2 short ones."""
    from hermes_state import SessionDB

    db = SessionDB(path)
    for s in range(12):
        sid = "sess-%02d" % s
        db.create_session(sid, "cli")
        db.append_message(sid, "user", "GOAL: port module %d; constraint: no new deps" % s)
        for i in range(30 if s < 10 else 2):
            cid = "%s-c%d" % (sid, i)
            db.append_message(sid, "assistant", "", tool_calls=[{"id": cid, "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"path": "src/m%d_%d.py" % (s, i), "content": "x"})}}])
            secret = s in secret_sessions and i == 3
            out = json.dumps({"password": 48213977}) if secret else ("written %d " % i) * 900
            db.append_message(sid, "tool", out, tool_call_id=cid, tool_name="write_file")
            db.append_message(sid, "user", "keep going %d" % i)
            db.append_message(sid, "assistant", "done %d" % i)
    db.close()
    return path


def test_sessions_with_a_hit_are_skipped_and_logged_by_id_and_count_only(tmp_path, caplog):
    db = write_db(tmp_path / "state.db", {1, 4})
    with caplog.at_level(logging.WARNING):
        loaded = run.load_sessions(db, 10)

    assert sorted(s.session_id for s in loaded) == ["sess-%02d" % s for s in range(10) if s not in (1, 4)]
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "sess-01" in logged and "sess-04" in logged and "48213977" not in logged


def test_too_few_clean_sessions_refuse_the_run_before_any_model_call(tmp_path, capsys):
    db = write_db(tmp_path / "state.db", {1, 4})
    with cq.fake_llm(model("## Goal\nx")) as calls, judged(model("## Goal\nx")) as asked:
        code = run.main(["gate", "--db", str(db), "--sessions", "10", "--tasks", "0"], config=applied_config())

    out, err = capsys.readouterr()
    assert code == 2 and calls == [] and asked == [], "refused before any model call"
    assert "egress sent" not in out and "8 clean" in err and "48213977" not in out + err
