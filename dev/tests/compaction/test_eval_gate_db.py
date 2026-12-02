"""The ``gate`` command's ``--db`` refusal (AGR-046): the user's ``state.db`` is never opened, whatever its spelling.

``HERMES_HOME`` is a private temp home (conftest); the model boundary is never reached.
"""
import pytest
from cq_eval_world import applied_config

from compaction.eval import run


def test_gate_refuses_state_db_spelled_in_another_case_before_opening_it(tmp_path, monkeypatch, capsys):
    """Astra SG r2 #1: on a case-insensitive volume ``State.db`` is the user's state.db; it is never opened."""
    import os
    import sqlite3

    home = tmp_path / "hh"
    home.mkdir()
    (home / "state.db").write_bytes(b"")
    monkeypatch.setenv("HERMES_HOME", str(home))
    if not (home / "STATE.DB").exists():
        pytest.skip("the temp filesystem is case-sensitive")
    connects = []
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: connects.append(a) or (_ for _ in ()).throw(AssertionError))

    code = run.main(["gate", "--db", str(home / "State.db"), "--sessions", "10", "--tasks", "0"], config=applied_config())

    assert code == 2 and connects == [] and "state.db" in capsys.readouterr().err
    assert os.path.samefile(home / "State.db", home / "state.db")
