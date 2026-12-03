"""End-to-end scenarios 4 and 5 of compaction-quality through real in-process Hermes agents.

Spill: Hermes's plugin manager loads ``compaction`` from a private ``HERMES_HOME``; a real terminal
call prints 50000 characters and the result passes the installed ``transform_tool_result`` hook on its
way into the agent's history. Evaluation: ten long sessions are written to the home's ``state.db`` by
real agent runs, then the ``gate`` command scores stock and the engine on them and runs the two scripted
tasks. Fakes: the main model (a local endpoint) and the summary/probe/judge model ``call_llm``.
"""
import os
import re
import stat
import time

import cq_contract as cq
import pytest
from cq_e2e_host import hermes_home, loaded_module, new_agent, scripted, terminal_json
from cq_fake_provider import FakeProvider, scripted_reader
from cq_eval_world import judged, local_route
from cq_int_world import applied_config, gate_model

from compaction.eval import probes, run

PRINT_50K = "python3 -c \"[print('build line %05d' % i) for i in range(2940)]\""  # 2940 x 17 = 49980 chars


@pytest.fixture(autouse=True)
def clean_plugins():
    yield
    import hermes_cli.plugins as host_plugins

    host_plugins._reset_plugin_managers_for_tests()


def run_terminal(provider, session_id, command=PRINT_50K, extra=()):
    provider.policy = scripted([{"tool": "terminal", "args": {"command": command}}, *extra])
    agent = new_agent(provider, session_id)
    return agent.run_conversation("Run the build and show me the output.", conversation_history=[])["messages"]


def test_REQ_009__spill_keeps_everything_recoverable(monkeypatch, tmp_path):
    home = hermes_home(monkeypatch, tmp_path)
    spill = loaded_module("compaction", "spill")
    root = home / "cache" / "recall-spill"
    aged = root / "old-session" / "aged.txt"
    aged.parent.mkdir(parents=True)
    aged.write_text("from last month")
    os.utime(aged, (time.time() - 15 * 86400,) * 2)
    big = tmp_path / "big.log"
    big.write_text("".join("log row %05d\n" % i for i in range(1000)))

    with FakeProvider(scripted([])) as provider:
        history = run_terminal(provider, "e2e-spill", extra=[{"tool": "read_file", "args": {"path": str(big)}}])
        result = next(m for m in history if m.get("role") == "tool" and "build line 00000" in str(m["content"]))
        path = cq.spill_path_in(result["content"], home)
        assert path is not None and path.parent == root / "e2e-spill"
        assert all("build line %05d" % i in path.read_text() for i in (0, 1470, 2939)), "the full output on disk"
        assert len(result["content"]) < 1500 + 400 and "build line 02939" not in result["content"]
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700 and stat.S_IMODE(root.stat().st_mode) == 0o700
        assert not aged.exists(), "files older than 14 days are removed"
        read = terminal_json(history, "log row 00999") or {}
        assert cq.spill_path_in(str(read), home) is None, "read_file results are never spilled"

        monkeypatch.setattr(spill, "CAP_BYTES", path.stat().st_size + 1000)  # room for one output only
        os.utime(path, (time.time() - 600,) * 2)
        run_terminal(provider, "e2e-spill-2")
        assert not path.exists() and any((root / "e2e-spill-2").iterdir()), "beyond the cap, oldest first"

        (root / "e2e-blocked").write_text("a file where the session folder should go")
        with cq.captured_warnings() as warnings:
            blocked = run_terminal(provider, "e2e-blocked")
    inline = next(str(m["content"]) for m in blocked if m.get("role") == "tool" and "build line 00000" in str(m["content"]))
    assert "spill warning" in inline and cq.spill_path_in(inline, home) is None and "build line 02939" not in inline
    assert any("spill write failed" in w.getMessage() for w in warnings)


def write_long_sessions(provider, db_path, count=10, edits=20):
    """``count`` real agent runs, each a goal plus ``edits`` file writes, stored in ``db_path`` (a separate
    session database: the gate refuses the home's state.db, AGR-046)."""
    from hermes_state import SessionDB

    db = SessionDB(db_path)
    try:
        for s in range(count):
            work = db.db_path.parent / "work" / ("s%02d" % s)
            provider.policy = scripted([{"tool": "write_file", "args": {"path": str(work / ("m%d.py" % i)),
                                                                        "content": "x = %d\n" % i}}
                                        for i in range(edits)] + [{"content": "Module %d ported." % s}])
            new_agent(provider, "e2e-eval-%02d" % s, session_db=db).run_conversation(
                "GOAL: port module %d; constraint: no new deps" % s, conversation_history=[])
    finally:
        db.close()
    return db.db_path


@pytest.mark.parametrize("case", ["switch-allowed", "category-below-stock"])
def test_REQ_017__evaluation_gates_the_switch(monkeypatch, tmp_path, capsys, case):
    home = hermes_home(monkeypatch, tmp_path)
    readers = iter(scripted_reader, None)
    with FakeProvider(scripted([])) as provider:
        db_path = write_long_sessions(provider, tmp_path / "synthetic.db")
        assert db_path != home / "state.db"

        def route():  # each scripted task run gets a fresh reader policy
            provider.policy = next(readers)
            return provider.agent_kwargs()

        local_route(monkeypatch, provider)
        with cq.fake_llm(gate_model(case == "category-below-stock")), judged(gate_model(case == "category-below-stock")):
            code = run.main(["gate", "--db", str(db_path), "--sessions", "10", "--tasks", "2"],
                            config=applied_config(), task_route=route)

    out = capsys.readouterr().out
    assert all(re.search(r"^%s\s+\d\.\d\d\s+\d\.\d\d\s+\d+\s+\d+$" % c, out, re.M) for c in probes.CATEGORIES)
    assert re.search(r"never-drop fields kept: 100\.0 % over 10 sessions", out)
    assert len(re.findall(r"^task \S+: with compaction (passed|failed) \(\d+ compactions\); without passed$",
                          out, re.M)) == 2
    if case == "switch-allowed":
        assert code == 0 and "PASS: context.engine: quality may be enabled" in out
    else:
        assert code == 1 and re.search(r"REFUSED: \w+: quality won 0 and lost 10 of 10 sessions against stock", out)
