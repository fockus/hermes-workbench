"""Synthetic sessions for the AGR-008 gate (AGR-046): the generator, its bounds and call cap, and the gate on its database.

The agents are fakes that write their turns into the session database they are given, so no model is
called; some tests run a real in-process ``AIAgent`` against a local fake endpoint (``FakeProvider``).
Every test is offline. ``HERMES_HOME`` is a private temp home (conftest), so its ``state.db`` stands for
the user's real one: it must never be opened. Refusals and isolation live in ``test_eval_synth_refusal.py``.
"""
import os
import socket
import sqlite3
import subprocess
from pathlib import Path

import cq_contract as cq
import cq_synth_world
import pytest
from cq_eval_world import applied_config, judged, model
from cq_synth_world import generate_main, real_state_db

from compaction.eval import run, synth, synth_tasks

# fixtures, bound by assignment so pytest collects them (the autouse offline guard included)
nothing_leaves_the_machine, opened = cq_synth_world.nothing_leaves_the_machine, cq_synth_world.opened

SUMMARY = ("## Goal\nship the parser\n\n## Constraints & Preferences\nno new deps\n\n## Key Decisions\nuse v2\n\n"
           "## Current Work\nsrc/p.py\n\n## Next Step\nrun the tests")


def test_generator_writes_12_long_sessions_into_the_separate_db_and_never_opens_state_db(tmp_path, opened, capsys):
    made, lookups = [], []

    def egress_is_armed():
        with pytest.raises(socket.gaierror, match="egress refused"):
            socket.getaddrinfo("example.com", 443)
        lookups.append(True)

    code, db = generate_main(tmp_path, made, check=egress_is_armed)

    out = capsys.readouterr().out
    loaded = run.load_sessions(db, 20)
    assert code == 0 and len(made) == 12 and lookups, "12 agents, each under the egress tripwire"
    assert len(loaded) == 12 and all(len(s) + len(s.future) >= 40 for s in loaded)
    with sqlite3.connect(db) as con:
        users = [n for (n,) in con.execute("SELECT count(*) FROM messages WHERE role = 'user' GROUP BY session_id")]
    assert users == [7] * 12, "7 scripted turns in every session"
    assert {o["session_db"].db_path for o in made} == {db} and all(Path(p) != real_state_db() for p in opened)
    assert not real_state_db().exists()
    assert "12 of 12 sessions have at least 40 messages" in out and "--db %s" % db in out


def test_every_task_has_7_turns_and_the_default_cap_stays_within_720_calls(tmp_path, capsys):
    printed = []

    def record_output():
        printed.append(capsys.readouterr().out)

    code, _ = generate_main(tmp_path, [], check=record_output)

    assert {len(t.turns(Path("/r"))) for t in synth_tasks.TASKS} == {7} and synth.TURNS == 7
    assert code == 0 and len(printed) == 12 * 7
    assert "12 sessions x 7 turns x at most 8 model calls" in printed[0]
    assert "at most 672 model calls" in printed[0], "the cap, summary calls included, is on screen before the first turn"
    assert synth.call_cap(12, synth.MAX_ITERATIONS) <= 720, "AGR-051/052 cost bound at the defaults"


def test_a_turn_starts_only_while_its_iterations_and_summary_call_fit_the_call_cap(tmp_path, capsys):
    made, calls = [], []

    # every turn exhausts its 5 iterations, and its summary request comes back empty once: 7 real calls a turn
    code, db = generate_main(tmp_path, made, "--max-iterations", "5", "--max-calls", "60", calls=calls)

    out = capsys.readouterr().out
    assert code == 1, "too few long sessions for the gate"
    assert all(o["max_iterations"] == 5 for o in made)
    # session 1 spends 49; session 2 starts (49+7<=60), runs one turn (56), and its 2nd turn would reach 63
    assert len(calls) == 8 and sum(calls) == 56 <= 60, "the per-turn check stops session 2 after one turn"
    assert "at most 60 model calls" in out and "56 model calls spent" in out


def test_the_gate_scores_the_synthetic_db(tmp_path, capsys):
    _, db = generate_main(tmp_path, [])

    with cq.fake_llm(model(SUMMARY)), judged(model(SUMMARY)):
        code = run.main(["gate", "--db", str(db), "--sessions", "10", "--tasks", "0"], config=applied_config())

    assert code == 0 and "PASS" in capsys.readouterr().out
    assert run.MIN_SESSIONS == 10


def test_synthetic_sessions_hold_no_secret_shaped_text():
    text = [{"role": "user", "content": turn} for t in synth_tasks.TASKS for turn in t.turns(Path("/tmp/r"))]
    text += [{"role": "tool", "content": body} for t in synth_tasks.TASKS for _, body in t.files]

    assert len(synth_tasks.TASKS) >= 12 and run.scan.hits(text) == 0


def test_each_task_seeds_a_committed_git_repo_whose_tests_fail(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
    for task in synth_tasks.TASKS:
        repo = synth.prepare_repo(task, tmp_path / task.name)
        log = subprocess.run(["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True, env=env)
        tests = subprocess.run(["python3", "-m", "unittest", "-q"], cwd=repo, capture_output=True, text=True, env=env)
        assert log.returncode == 0 and len(log.stdout.splitlines()) == 1, task.name
        assert tests.returncode != 0 and "Error" in tests.stderr, task.name


def test_a_real_agent_persists_its_turns_into_the_given_db(tmp_path, opened):
    from cq_fake_provider import FakeProvider, tool_call

    def policy(messages):
        last = messages[-1]
        if last.get("role") == "user":
            return {"tool_calls": [tool_call("r%d" % len(messages), "read_file", {"path": "README.md"})]}
        return {"content": "read it"}

    db = tmp_path / "synthetic.db"
    with FakeProvider(policy) as provider:
        results = synth.generate(db, synth_tasks.TASKS[:1], max_iterations=3, max_calls=30,
                                 route=provider.agent_kwargs(), out=lambda line: None)

    (sid, count), = results
    assert count >= 7 * 4 and sid.startswith("synth-bug-fix-average-")
    assert all(Path(p) != real_state_db() for p in opened) and not real_state_db().exists()


def test_the_agents_terminal_runs_in_the_task_repo_not_the_launch_directory(tmp_path):
    """Astra SG r1 #1: a bare ``git`` command (no ``workdir``) runs in the session's repo, so a scripted
    ``git commit -am`` can never land in the checkout the generator was launched from."""
    from cq_fake_provider import FakeProvider, tool_call

    seen = {}

    def policy(messages):
        last = messages[-1]
        users = [str(m.get("content")) for m in messages if m.get("role") == "user"]
        if users:
            seen.setdefault("repo", users[0].split("The repository is ", 1)[-1].split(" (a git repo)", 1)[0])
        if last.get("role") == "user":
            return {"tool_calls": [tool_call("t%d" % len(messages), "terminal",
                                             {"command": "git rev-parse --show-toplevel"})]}
        if last.get("role") == "tool":
            seen.setdefault("outputs", []).append(str(last.get("content")))
        return {"content": "ok"}

    with FakeProvider(policy) as provider:
        synth.generate(tmp_path / "synthetic.db", synth_tasks.TASKS[:1], max_iterations=3, max_calls=60,
                       route=provider.agent_kwargs(), out=lambda line: None)

    repo = os.path.realpath(seen["repo"])
    assert seen["outputs"] and all(repo in o for o in seen["outputs"]), seen["outputs"][:1]
    from tools import terminal_tool
    assert not [k for k in terminal_tool._session_cwd if "synth-" in k], "the session's cwd record is cleared"


def test_exhausted_turns_with_an_empty_first_summary_stay_within_the_printed_cap(tmp_path):
    """Astra SG r1 #3: Hermes retries an empty iteration summary once, so an exhausted turn costs
    ``max_iterations + 2`` real requests; the cap reserves and charges that many."""
    from agent.context_compressor import MAX_ITERATIONS_SUMMARY_REQUEST
    from cq_fake_provider import FakeProvider, tool_call

    nudges = []

    def policy(messages):
        last = messages[-1] if messages else {}
        if last.get("role") == "user" and MAX_ITERATIONS_SUMMARY_REQUEST in str(last.get("content")):
            nudges.append(True)
            return {"content": "" if len(nudges) % 2 else "summary of the turn"}
        return {"tool_calls": [tool_call("r%d" % len(messages), "read_file", {"path": "README.md"})]}

    cap = synth.call_cap(1, 1)
    with FakeProvider(policy) as provider:
        synth.generate(tmp_path / "synthetic.db", synth_tasks.TASKS[:1], max_iterations=1, max_calls=cap,
                       route=provider.agent_kwargs(), out=lambda line: None)

    chats = [r for r in provider.requests if r.get("messages")]
    assert nudges, "the turns ran out of iterations"
    assert len(chats) <= cap, "%d real requests over the printed cap of %d" % (len(chats), cap)
