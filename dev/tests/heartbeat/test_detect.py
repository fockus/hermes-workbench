"""kanban-heartbeat Task 3: detection on stock kanban boards (REQ-002, REQ-019).

Boards are built with stock ``kanban_db`` calls on a temporary kanban home with a frozen clock; each rule is
checked one second before its threshold and exactly at it."""

import pytest
from kh_contract_board import STALE, Board, kb
from kh_contract_harness import RecordingContext

MIN, HOUR = 60, 3600


def _findings(env, board, settings=None, disabled=frozenset()):
    from heartbeat import detect
    from heartbeat.store import Store
    from heartbeat.tick import Tick

    tick = Tick(RecordingContext(settings), Store(env.state / "heartbeat.db"), env.clock.now, disabled)
    return detect.scan(board.conn, "default", tick)


def _kinds(findings, task_id):
    return [f.kind for f in findings if f.task_id == task_id]


def test_detect_dead_worker_gives_stale_running(hb_env):
    board = Board(hb_env)
    dead = board.dead("dead executor")
    hb_env.clock.advance(STALE)

    (finding,) = [f for f in _findings(hb_env, board) if f.kind == "stale_running"]

    task, last_event = board.task(dead), kb().list_events(board.conn, dead)[-1].id
    assert finding.task_id == dead and finding.board == "default" and finding.lane == "coder"
    assert finding.fingerprint == "running|coder|%s|%s" % (task.current_run_id, last_event)


@pytest.mark.parametrize("rule, make, threshold", [
    ("no_progress", lambda b: b.claimed("silent run"), 30 * MIN),
    ("unassigned", lambda b: b.create("nobody's", assignee=None), HOUR),
    ("long_review", lambda b: b.review("waiting review"), 24 * HOUR),
    ("needs_input", lambda b: b.needs_input("asked", "which API version?"), 24 * HOUR),
])
def test_detect_own_rule_fires_at_its_threshold_not_before(hb_env, rule, make, threshold):
    board = Board(hb_env)
    task_id = make(board)
    start = hb_env.clock.now

    hb_env.clock.now = start + threshold - 1
    before = _kinds(_findings(hb_env, board), task_id)
    hb_env.clock.now = start + threshold
    at = _kinds(_findings(hb_env, board), task_id)

    assert rule not in before
    assert at.count(rule) == 1


def test_detect_threshold_comes_from_config_minutes(hb_env):
    board = Board(hb_env)
    task_id = board.claimed("silent run")
    hb_env.clock.advance(10 * MIN)

    found = _kinds(_findings(hb_env, board, {"thresholds": {"no_progress": 10}}), task_id)

    assert "no_progress" in found


def test_detect_bad_config_threshold_falls_back_to_the_default(hb_env):
    board = Board(hb_env)
    task_id = board.claimed("silent run")
    hb_env.clock.advance(10 * MIN)

    found = _kinds(_findings(hb_env, board, {"thresholds": {"no_progress": "soon"}}), task_id)

    assert "no_progress" not in found


def test_detect_expired_team_claim_gives_claim_finding_at_its_timeout(hb_env):
    board = Board(hb_env)
    claim = board.claimed("team card", assignee="team-alpha", ttl=300)
    start = hb_env.clock.now

    hb_env.clock.now = start + 299
    before = _kinds(_findings(hb_env, board), claim)
    hb_env.clock.now = start + 300
    at = [f for f in _findings(hb_env, board) if f.task_id == claim and f.kind == "claim_expired"]

    assert "claim_expired" not in before
    assert len(at) == 1 and at[0].lane == "team-alpha"


def test_detect_watchdog_needs_input_block_found_after_24h(hb_env):
    board = Board(hb_env)
    reason = "compaction-quality watchdog: no progress in 3 turns — continue?"
    watchdog = board.needs_input("watchdog stop", reason)
    hb_env.clock.advance(24 * HOUR)

    (finding,) = [f for f in _findings(hb_env, board) if f.task_id == watchdog and f.kind == "needs_input"]

    assert reason in finding.detail


def test_detect_one_finding_per_task_and_kind(hb_env, monkeypatch):
    import hermes_cli.kanban_diagnostics as kd

    board = Board(hb_env)
    task_id = board.claimed("silent run")
    hb_env.clock.advance(40 * MIN)
    real = kd.compute_task_diagnostics

    def twice(task, events, runs, **kwargs):  # looked up on the module at call time (KH-C convention 2)
        found = real(task, events, runs, **kwargs)
        extra = kd.Diagnostic(kind="stale_running", severity="error", title="dead", detail="run 1")
        return found + [extra, kd.Diagnostic(kind="stale_running", severity="error", title="dead", detail="run 2")]

    monkeypatch.setattr(kd, "compute_task_diagnostics", twice)
    kinds = _kinds(_findings(hb_env, board), task_id)

    assert kinds.count("stale_running") == 1
    assert kinds.count("no_progress") == 1
    assert len(kinds) == len(set(kinds))


def test_detect_disabled_stock_diagnostics_keeps_own_rules(hb_env):
    board = Board(hb_env)
    dead = board.dead("dead executor")
    hb_env.clock.advance(STALE)

    kinds = _kinds(_findings(hb_env, board, disabled=frozenset({"stock_diagnostics"})), dead)

    assert "stale_running" not in kinds
    assert "no_progress" in kinds


def test_tick_runs_real_detection_on_every_board(hb_env):
    import heartbeat.tick as tick

    main, second = Board(hb_env), Board(hb_env, "second")
    on_main, on_second = main.dead("dead on main"), second.dead("dead on second")
    hb_env.clock.advance(STALE)
    seen = []

    def record(findings, t):
        seen.extend((f.board, f.task_id, f.kind) for f in findings)
        return []

    tick.run(RecordingContext(), tick.Ports(route=record))

    assert ("default", on_main, "stale_running") in seen
    assert ("second", on_second, "stale_running") in seen


def test_tick_default_pass_reads_the_default_board_while_second_is_current(hb_env):
    import heartbeat.tick as tick

    main, second = Board(hb_env), Board(hb_env, "second")
    on_main, on_second = main.dead("dead on main"), second.dead("dead on second")
    kb().set_current_board("second")
    hb_env.clock.advance(STALE)
    seen = []

    def record(findings, t):
        seen.extend((f.board, f.task_id) for f in findings if f.kind == "stale_running")
        return []

    tick.run(RecordingContext(), tick.Ports(route=record))

    assert ("default", on_main) in seen
    assert ("default", on_second) not in seen


def test_detect_expired_claim_of_a_profile_worker_is_left_to_the_dispatcher(hb_env):
    coder = hb_env.hermes_home / "profiles" / "coder"
    coder.mkdir(parents=True)
    (coder / "config.yaml").write_text("{}\n", encoding="utf-8")
    board = Board(hb_env)
    profile = board.claimed("profile card", assignee="coder", ttl=300)
    team = board.claimed("team card", assignee="team-alpha", ttl=300)
    hb_env.clock.advance(300)

    found = _findings(hb_env, board)

    assert "claim_expired" not in _kinds(found, profile)
    assert "claim_expired" in _kinds(found, team)


def test_detect_stock_rules_use_the_user_kanban_config(hb_env):
    (hb_env.hermes_home / "config.yaml").write_text(
        "kanban:\n  diagnostics:\n    stranded_threshold_seconds: 7200\n", encoding="utf-8")
    board = Board(hb_env)
    task_id = board.create("waiting for a worker")
    hb_env.clock.advance(40 * MIN)

    assert "stranded_in_ready" not in _kinds(_findings(hb_env, board), task_id)


def test_detect_triage_card_reaches_the_stock_rules(hb_env, monkeypatch):
    import hermes_cli.kanban_diagnostics as kd

    board = Board(hb_env)
    task_id = board.create("to triage")
    board.conn.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (task_id,))
    seen = []

    def record(task, events, runs, **kwargs):
        seen.append(task.id)
        return []

    monkeypatch.setattr(kd, "compute_task_diagnostics", record)
    _findings(hb_env, board)

    assert task_id in seen


def test_tick_without_the_stock_diagnostics_module_keeps_own_rules_and_warns(hb_env, monkeypatch):
    import sys

    import heartbeat
    import heartbeat.tick as tick

    board = Board(hb_env)
    silent = board.claimed("silent run")
    hb_env.clock.advance(40 * MIN)
    monkeypatch.delitem(sys.modules, "heartbeat.detect", raising=False)
    monkeypatch.delattr(heartbeat, "detect", raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_diagnostics", None)
    seen = []

    def record(findings, t):
        seen.extend((f.task_id, f.kind) for f in findings)
        return []

    lines = tick.run(RecordingContext(), tick.Ports(route=record))

    assert (silent, "no_progress") in seen
    assert any("stock_diagnostics" in line for line in lines)


def test_detect_expired_claim_with_no_assignee_is_left_to_the_dispatcher(hb_env):
    board = Board(hb_env)
    task_id = board.claimed("orphan claim", assignee="team-alpha", ttl=300)
    board.conn.execute("UPDATE tasks SET assignee = NULL WHERE id = ?", (task_id,))
    hb_env.clock.advance(300)

    assert "claim_expired" not in _kinds(_findings(hb_env, board), task_id)


def test_tick_changed_config_reader_disables_stock_rules_and_keeps_own_rules(hb_env, monkeypatch):
    import hermes_cli.config as config

    import heartbeat.tick as tick

    board = Board(hb_env)
    silent = board.claimed("silent run")
    hb_env.clock.advance(40 * MIN)
    monkeypatch.setattr(config, "load_config_readonly", lambda path: {})
    seen = []

    def record(findings, t):
        seen.extend((f.task_id, f.kind) for f in findings)
        return []

    lines = tick.run(RecordingContext(), tick.Ports(route=record))

    assert (silent, "no_progress") in seen
    assert any("load_config_readonly" in line and "stock_diagnostics" in line for line in lines)


def test_tick_pinned_kanban_db_is_scanned_once_on_the_pinned_file(hb_env, monkeypatch, tmp_path):
    from hermes_cli.kanban_db_connect import connect

    import heartbeat.tick as tick

    Board(hb_env).create("on default")
    Board(hb_env, "second").create("on second")
    pinned = tmp_path / "pinned" / "kanban.db"
    pinned.parent.mkdir()
    connect(db_path=pinned).close()
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    files = []

    def record(conn, board, t):
        files.append(conn.execute("PRAGMA database_list").fetchone()[2])
        return []

    tick.run(RecordingContext(), tick.Ports(detect=record))

    assert files == [str(pinned)]
