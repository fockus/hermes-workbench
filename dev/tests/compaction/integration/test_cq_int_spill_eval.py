"""Integration scenarios 4 and 5 of compaction-quality (REQ-009, 024, 025, 017, 018).

Spill runs through the hook ``register(ctx)`` installs, on a real filesystem under a private
``HERMES_HOME``. The evaluation runs the ``gate`` command over a ``state.db`` written by Hermes's own
``SessionDB``, with the scripted tasks in in-process agents. Fakes: the summary/probe/judge model
``call_llm`` and the main model of the tasks (a local OpenAI-compatible endpoint).
"""
import os
import re
import stat
import time

import cq_contract as cq
import pytest
from cq_fake_provider import FakeProvider, scripted_reader
from cq_eval_world import judged, local_route
from cq_int_world import applied_config, gate_model, private_home

from compaction.eval import probes, run
from compaction.plugin import register, spill


def spill_hook(monkeypatch, tmp_path):
    home = private_home(monkeypatch, tmp_path)
    ctx = cq.FakeContext()
    register(ctx)
    (hook,) = ctx.hooks["transform_tool_result"]
    return home, hook


def test_REQ_009__spill_keeps_everything_recoverable(monkeypatch, tmp_path):
    home, hook = spill_hook(monkeypatch, tmp_path)
    root = home / "cache" / "recall-spill"
    aged = root / "old-session" / "aged.txt"
    aged.parent.mkdir(parents=True)
    aged.write_text("from last month")
    os.utime(aged, (time.time() - 15 * 86400,) * 2)
    output = "".join("build line %05d\n" % i for i in range(3200))[:50_000]

    replaced = hook(result=output, session_id="int-spill", tool_call_id="call-1", tool_name="terminal")

    path = cq.spill_path_in(replaced, home)
    assert path is not None and path.read_text() == output and replaced.startswith(output[:1500])
    assert output[1500:1600] not in replaced and len(replaced) < 1500 + 400
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700 and stat.S_IMODE(root.stat().st_mode) == 0o700
    assert not aged.exists(), "files older than 14 days are removed"
    assert hook(result=output, session_id="int-spill", tool_call_id="r", tool_name="read_file") is None

    monkeypatch.setattr(spill, "CAP_BYTES", 120_000)
    for n in (2, 3):
        os.utime(path, (time.time() - 100 * n,) * 2)
        hook(result=output, session_id="int-spill", tool_call_id="call-%d" % n, tool_name="terminal")
    assert not path.exists() and list((root / "int-spill").glob("call-3-*.txt")), "the oldest output goes first"

    (root / "blocked").write_text("a file where the session folder should go")  # the folder cannot be made
    with cq.captured_warnings() as warnings:
        inline = hook(result=output, session_id="blocked", tool_call_id="c", tool_name="terminal")
    assert inline.startswith(output[:1500]) and "spill warning" in inline and cq.spill_path_in(inline, home) is None
    assert any("spill write failed" in w.getMessage() for w in warnings)


@pytest.fixture
def state_db(monkeypatch, tmp_path):
    """Ten long sessions and two short ones, written through Hermes's SessionDB."""
    from hermes_state import SessionDB

    private_home(monkeypatch, tmp_path)
    db = SessionDB(tmp_path / "state.db")
    for s in range(12):
        sid = "int-%02d" % s
        db.create_session(sid, "cli")
        db.append_message(sid, "user", "GOAL: port module %d; constraint: no new deps" % s)
        for i in range(30 if s < 10 else 2):
            cid = "%s-c%d" % (sid, i)
            db.append_message(sid, "assistant", "", tool_calls=[cq.tool_call(cid, "write_file", {
                "path": "src/m%d_%d.py" % (s, i), "content": "x"})["tool_calls"][0]])
            db.append_message(sid, "tool", ("written %d " % i) * 900, tool_call_id=cid, tool_name="write_file")
            db.append_message(sid, "user", "keep going %d" % i)
            db.append_message(sid, "assistant", "done %d" % i)
    db.close()
    return tmp_path / "state.db"


@pytest.mark.parametrize("case", ["switch-allowed", "one-session-lost", "category-below-stock"])
def test_REQ_017__evaluation_gates_the_switch(state_db, capsys, monkeypatch, case):
    """REQ-018 (AGR-058): one lost session per category is noise and passes; 10 lost refuse."""
    readers = iter(scripted_reader, None)
    policy = {}
    models = {"switch-allowed": (False,), "one-session-lost": (True, "port module 3"), "category-below-stock": (True,)}
    with FakeProvider(lambda messages: policy["now"](messages)) as provider, \
            cq.fake_llm(gate_model(*models[case])), judged(gate_model(*models[case])):
        local_route(monkeypatch, provider)

        def route():
            policy["now"] = next(readers)
            return provider.agent_kwargs()

        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "2"],
                        config=applied_config(), task_route=route)

    out = capsys.readouterr().out
    assert re.search(r"^category\s+stock\s+quality\s+wins\s+losses$", out, re.M)
    lost = {"switch-allowed": 0, "one-session-lost": 1, "category-below-stock": 10}[case]
    assert all(re.search(r"^%s\s+\d\.\d\d\s+\d\.\d\d\s+\d+\s+\d+$" % c, out, re.M) for c in probes.CATEGORIES)
    assert re.search(r"^constraints\s+1\.00\s+\d\.\d\d\s+0\s+%d$" % lost, out, re.M)
    assert re.search(r"never-drop fields kept: 100\.0 % over 10 sessions", out)
    assert len(re.findall(r"^task \S+: with compaction (passed|failed) \(\d+ compactions\); without passed$",
                          out, re.M)) == 2
    if case != "category-below-stock":
        assert code == 0 and "PASS: context.engine: quality may be enabled" in out
    else:
        assert code == 1 and re.search(r"REFUSED: \w+: quality won 0 and lost 10 of 10 sessions against stock", out)
