"""Shared world of the synthetic-session tests (AGR-046): the offline guard, the fake agent that writes its
turns into the session database it is given, the database-open recorder and the ``generate`` driver.

``HERMES_HOME`` is a private temp home (conftest), so its ``state.db`` stands for the user's real one.
"""
import json
import os
import sqlite3
from pathlib import Path

import pytest
from cq_eval_world import applied_config
from cq_offline import offline

from compaction.eval import synth


@pytest.fixture(autouse=True)
def nothing_leaves_the_machine():
    with offline() as refused:
        yield
    assert refused == [], "a model or network call left the machine"


def real_state_db():
    return Path(os.environ["HERMES_HOME"]) / "state.db"


class FakeAgent:
    """Writes each turn into its ``session_db``: the user turn, ``steps`` edit calls and results, a reply."""

    def __init__(self, options, made, steps=4, check=None, calls=None):
        self.options, self.steps, self.check, self.calls = options, steps, check, calls
        made.append(options)
        options["session_db"].create_session(options["session_id"], "cli")

    def run_conversation(self, message, conversation_history, task_id=None):
        assert task_id == self.options["session_id"], "one stable task id, the session's, for every turn"
        if self.check:
            self.check()
        sid, db = self.options["session_id"], self.options["session_db"]
        turn = len(conversation_history)
        new = [{"role": "user", "content": message}]
        for i in range(self.steps):
            cid = "%s-%d-%d" % (sid, turn, i)
            new += [{"role": "assistant", "content": "", "tool_calls": [{"id": cid, "type": "function", "function": {
                "name": "write_file", "arguments": json.dumps({"path": "src/f%d_%d.py" % (turn, i), "content": "x"})}}]},
                    {"role": "tool", "content": "written %d" % i, "tool_call_id": cid, "tool_name": "write_file"}]
        new.append({"role": "assistant", "content": "done with turn %d" % turn})
        api_calls = self.steps + 1
        if self.calls is not None:
            # after an exhausted turn Hermes sends a toolless summary request it leaves out of api_calls, and
            # retries it once when the reply is empty: two real calls in the worst case
            self.calls.append(api_calls + (2 if api_calls >= self.options["max_iterations"] else 0))
        for m in new:
            db.append_message(sid, m["role"], m["content"], tool_calls=m.get("tool_calls"),
                              tool_call_id=m.get("tool_call_id"), tool_name=m.get("tool_name"))
        return {"messages": conversation_history + new, "api_calls": api_calls}


@pytest.fixture
def opened(monkeypatch):
    """Every database path a SessionDB or sqlite3 connection opens during the test."""
    import hermes_state

    paths, init, connect = [], hermes_state.SessionDB.__init__, sqlite3.connect

    def session_db(self, db_path=None, *args, **kwargs):
        paths.append(str(db_path))
        return init(self, db_path, *args, **kwargs)

    def sqlite_connect(database, *args, **kwargs):
        paths.append(str(database))
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(hermes_state.SessionDB, "__init__", session_db)
    monkeypatch.setattr(sqlite3, "connect", sqlite_connect)
    return paths


def generate_main(tmp_path, made, *extra, config=None, check=None, calls=None):
    db = tmp_path / "synthetic" / "sessions.db"
    argv = ["generate", "--db", str(db), *extra]
    code = synth.main(argv, config=applied_config() if config is None else config, route={"model": "fake"},
                      make_agent=lambda options: FakeAgent(options, made, check=check, calls=calls))
    return code, db
