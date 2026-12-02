"""Restart recovery (judge-A G11): a transient read failure never becomes persisted state."""

from sa_phase1 import kanban_rows

GOAL = "Review the parser module and report every defect you find in detail"


def _left_running(boot, name, sid):
    h = boot()
    h.spawn("main-a", GOAL, sid, name=name)  # never stopped: the process restarts under it
    return boot()


# G11 names.py:200 — a failed state.db read is not "no continuable agents"; the board is checked again later

def test_a_failed_state_db_read_marks_no_name_lost(boot, isolated_home):
    h = _left_running(boot, "alpha", "sa-0-eeee0001")
    (isolated_home / "state.db").write_bytes(b"not a sqlite database" * 64)

    h.fire("on_session_start", session_id="main-a", platform="cli")

    assert ("alpha", "sa-0-eeee0001", "running") in kanban_rows("names")
    (isolated_home / "state.db").unlink()
    h.fire("on_session_start", session_id="main-a", platform="cli")
    assert ("alpha", "sa-0-eeee0001", "lost") in kanban_rows("names")


def test_a_failed_board_read_leaves_the_board_to_be_checked_again(boot, monkeypatch):
    h = _left_running(boot, "beta", "sa-0-eeee0002")
    import sqlite3

    from subagents.kanban_store import KanbanStore

    real = KanbanStore.read

    def failing(self, sql, params=(), strict=False):
        if "state IN" in sql:
            if strict:
                raise sqlite3.OperationalError("database is locked")
            return []
        return real(self, sql, params, strict)

    with monkeypatch.context() as m:
        m.setattr(KanbanStore, "read", failing)
        h.fire("on_session_start", session_id="main-a", platform="cli")
    h.fire("on_session_start", session_id="main-a", platform="cli")

    assert ("beta", "sa-0-eeee0002", "lost") in kanban_rows("names")
