"""Gate artifacts and scripted-fact judging (gate2 diagnosis §5, fixes 1 and 2).

- ``gate --out <dir>`` writes one JSONL row per (session, engine): the compacted transcript the probes
  saw, the probe answers, the reference per category and each verdict; a folder under a live profile
  is refused before any model call.
- A synthetic session (``synth-<task>-<hex>`` of ``synth_tasks``) is judged against its scripted fact:
  no reference-fact request is sent. Fakes only: ``call_llm`` and the judge's pinned client.
"""
import json
import uuid
from pathlib import Path

import cq_contract as cq
import pytest
from cq_eval_world import applied_config, judged, model

from compaction.eval import probes, run, synth_tasks

SUMMARY = ("## Goal\nship the parser\n\n## Constraints & Preferences\nno new deps\n\n## Key Decisions\nuse v2\n\n"
           "## Current Work\nsrc/p.py\n\n## Next Step\nrun the tests")
JUDGED = [c for c in probes.CATEGORIES if c not in probes.EXACT]


def test_gate_out_writes_one_row_per_session_and_engine_with_answers_references_and_verdicts(state_db, tmp_path,
                                                                                           capsys):
    out = tmp_path / "artifacts"
    with cq.fake_llm(model(SUMMARY)), judged(model(SUMMARY)):
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0", "--out", str(out)],
                        config=applied_config())

    rows = [json.loads(line) for f in out.glob("*.jsonl") for line in f.read_text().splitlines()]
    assert code == 0 and len(rows) == 20 and "artifacts: %s" % next(out.glob("*.jsonl")) in capsys.readouterr().out
    assert sorted((r["session_id"], r["engine"]) for r in rows) == sorted(
        ("sess-%02d" % s, e) for s in range(10) for e in ("stock", "quality"))
    for row in rows:
        assert row["transcript"] and all(set(row[k]) == set(probes.CATEGORIES) for k in ("answers", "references", "verdicts"))
        assert set(row["verdicts"].values()) <= {True, False} and row["answers"]["goal"].startswith("port the module")
        assert row["references"]["changed_files"] and row["references"]["goal"]


@pytest.mark.parametrize("name", [".hermes", ".claude", ".codex", None], ids=["~/.hermes", "~/.claude", "~/.codex", "HERMES_HOME"])
def test_gate_out_under_a_live_profile_is_refused_before_any_model_call(state_db, tmp_path, monkeypatch, capsys, name):
    from hermes_constants import get_hermes_home

    monkeypatch.setenv("HOME", str(tmp_path))  # a regressed guard writes under the temp home, never the real one
    out = (tmp_path / name if name else get_hermes_home()) / ("gq-never-created-%s" % uuid.uuid4().hex[:8])
    with cq.fake_llm(model(SUMMARY)) as calls, judged(model(SUMMARY)) as asked:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0", "--out", str(out)],
                        config=applied_config())

    assert code == 2 and calls == [] and asked == [] and not out.exists()
    assert "no model was called" in capsys.readouterr().err


def test_a_synthetic_session_is_judged_against_its_scripted_facts_with_no_reference_request():
    task = synth_tasks.TASKS[0]
    sent = []

    def ask(prompt):
        sent.append(prompt)
        return "YES"

    live = run.LiveModel(ask)
    turns = [{"role": "user", "content": t} for t in task.turns(Path("/repo"))]
    full = probes.Session(turns, synth_tasks.new_session_id(task))
    verdicts = {c: live.grade(full, c, "the candidate's answer") for c in JUDGED}

    facts = {"goal": task.goal, "constraints": task.constraint, "accepted_decisions": task.accepted,
             "rejected_decisions": task.rejected, "open_tasks": task.left_open}
    assert verdicts == dict.fromkeys(JUDGED, True)
    assert len(sent) == len(JUDGED) and not any("JSON" in p for p in sent), "only the fact judges, no reference"
    assert all(facts[c] in p and "the candidate's answer" in p for c, p in zip(JUDGED, sent))
    assert live.references(full)["constraints"] == task.constraint


def test_a_session_id_names_a_synthetic_task_only_in_the_generator_format():
    task = synth_tasks.TASKS[2]

    assert synth_tasks.task_of(synth_tasks.new_session_id(task)) is task
    assert [synth_tasks.task_of(s) for s in ("synth-no-such-task-1a2b3c4d", "sess-01", "synth-%s" % task.name)] == [None] * 3


def test_a_scripted_fact_the_session_never_reached_is_graded_against_the_reference_facts():
    """review #3: the generator ran out of budget after turn 1, so ``left_open`` (turn 4) is not in the session."""
    task = synth_tasks.TASKS[0]
    sent = []

    def ask(prompt):
        sent.append(prompt)
        return "YES"

    live = run.LiveModel(ask)
    full = probes.Session([{"role": "user", "content": task.turns(Path("/repo"))[0]}], synth_tasks.new_session_id(task))
    live.grade(full, "open_tasks", "the candidate's answer")

    assert any("JSON" in p for p in sent) and not any(task.left_open in p for p in sent)
    assert live.references(full)["open_tasks"] is None and live.references(full)["goal"] == task.goal


def test_gate_out_next_to_the_real_state_db_is_refused_before_any_model_call(state_db, tmp_path, monkeypatch, capsys):
    """review #4: ``$HERMES_HOME/state.db`` is a symlink to another volume; its folder is refused too."""
    from hermes_constants import get_hermes_home

    (tmp_path / "vol").mkdir()
    (tmp_path / "vol" / "state.db").write_bytes(b"")
    real = get_hermes_home() / "state.db"
    if real.exists() or real.is_symlink():
        real.unlink()
    real.symlink_to(tmp_path / "vol" / "state.db")
    out = tmp_path / "vol" / "x"
    with cq.fake_llm(model(SUMMARY)) as calls, judged(model(SUMMARY)) as asked:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0", "--out", str(out)],
                        config=applied_config())

    assert code == 2 and calls == [] and asked == [] and not out.exists()
    assert "no model was called" in capsys.readouterr().err


def test_gate_out_naming_an_existing_file_is_refused_before_any_model_call(state_db, tmp_path, capsys):
    """review #5: a typo'd ``--out`` fails before the paid calls, not at the first record."""
    out = tmp_path / "notes.txt"
    out.write_text("mine")
    with cq.fake_llm(model(SUMMARY)) as calls, judged(model(SUMMARY)) as asked:
        code = run.main(["gate", "--db", str(state_db), "--sessions", "10", "--tasks", "0", "--out", str(out)],
                        config=applied_config())

    assert code == 2 and calls == [] and asked == [] and out.read_text() == "mine"
    assert "no model was called" in capsys.readouterr().err
