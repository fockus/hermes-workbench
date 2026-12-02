"""kanban-heartbeat Task 2: the CLI command, the tick lock, the board loop, the store, the cron install and the
contract probe (REQ-001, REQ-013, NFR-001, NFR-005). Every test runs on a temporary HERMES_HOME."""

import importlib.util
import sqlite3
import sys
import time
import types
from pathlib import Path

from kh_contract_board import Board, LockHolder
from kh_contract_harness import RecordingContext, model_modules
from kh_fakes import RecordingPorts, forget_model_clients


def test_tick_lock_held_second_tick_prints_skipped_and_scans_nothing(hb_env, load_plugin):
    import heartbeat.tick as tick

    Board(hb_env).create("a task")
    ports = RecordingPorts()
    holder = LockHolder(hb_env.state / "tick.lock")
    try:
        out = load_plugin().tick()
        lines = tick.run(RecordingContext(), ports.ports())
    finally:
        holder.release()

    assert "skipped" in out.lower()
    assert any("skipped" in line for line in lines)
    assert ports.calls == []


def test_tick_runs_detect_route_act_per_board_then_deliver_once(hb_env):
    import heartbeat.tick as tick

    Board(hb_env).create("on default")
    Board(hb_env, "second").create("on second")
    ports = RecordingPorts({"default": ["f1"], "second": ["f2"]}, lines=["[heartbeat] question line"])

    lines = tick.run(RecordingContext(), ports.ports())

    assert ports.calls == [
        ("detect", "default"), ("route", ("f1",)), ("act", (("decision", "f1"),)),
        ("detect", "second"), ("route", ("f2",)), ("act", (("decision", "f2"),)),
        ("deliver",),
    ]
    assert lines == ["[heartbeat] question line"]


def test_tick_empty_board_set_is_fast_and_imports_no_model_client(hb_env, load_plugin, monkeypatch):
    forget_model_clients(monkeypatch)
    began = time.monotonic()

    out = load_plugin().tick()

    assert time.monotonic() - began < 2
    assert out.strip() == ""
    assert model_modules() == []
    assert not (hb_env.hermes_home / "kanban.db").exists()  # an empty tick only reads boards


def test_install_twice_leaves_one_no_agent_cron_job_every_10_min(hb_env, load_plugin):
    from cron.jobs import list_jobs, use_cron_store

    surface = load_plugin({"deliver": "telegram,desktop"})
    with use_cron_store(hb_env.hermes_home):
        surface.cli("install")
        surface.cli("install")
        jobs = list_jobs(include_disabled=True)

    assert len(jobs) == 1
    job = jobs[0]
    assert job["name"] == "heartbeat" and job["no_agent"] is True
    assert job["deliver"] == "telegram,desktop"
    assert job["schedule"].get("minutes") == 10
    script = hb_env.hermes_home / "scripts" / job["script"]
    assert "hermes heartbeat tick" in script.read_text(encoding="utf-8")


def test_install_without_deliver_config_delivers_to_all_targets(hb_env, load_plugin):
    from cron.jobs import list_jobs, use_cron_store

    with use_cron_store(hb_env.hermes_home):
        load_plugin().cli("install")
        (job,) = list_jobs(include_disabled=True)

    assert job["deliver"] == "all"


def test_status_reports_whether_the_cron_job_is_installed(hb_env, load_plugin):
    from cron.jobs import use_cron_store

    surface = load_plugin()
    with use_cron_store(hb_env.hermes_home):
        before = surface.cli("status")
        surface.cli("install")
        after = surface.cli("status")

    assert "cron job: not installed" in before
    assert "cron job: installed" in after


def test_probe_changed_stock_signature_disables_its_rule_with_one_warning(hb_env, load_plugin, monkeypatch):
    import hermes_cli.kanban_diagnostics as kd

    import heartbeat.probe as probe

    monkeypatch.setattr(kd, "compute_task_diagnostics", lambda task: [])

    result = probe.check()
    out = load_plugin().tick()

    assert "stock_diagnostics" in result.disabled
    assert "reclaim" not in result.disabled
    warnings = [line for line in out.splitlines() if "compute_task_diagnostics" in line]
    assert len(warnings) == 1 and "stock_diagnostics" in warnings[0]


def test_probe_current_stock_surface_disables_nothing():
    import heartbeat.probe as probe

    result = probe.check()

    assert result.disabled == frozenset() and result.warning is None


def test_store_has_three_tables_and_counts_actions_of_the_last_24h(hb_env):
    from heartbeat.store import Store

    store = Store(hb_env.state / "heartbeat.db")
    store.journal("default", "t1", "reclaim", "stale_running", "table")
    store.count_action("default", "t1")
    hb_env.clock.advance(23 * 3600)
    store.count_action("default", "t1")
    assert store.actions_since("default", "t1", hours=24) == 2
    hb_env.clock.advance(2 * 3600)
    assert store.actions_since("default", "t1", hours=24) == 1

    with sqlite3.connect(hb_env.state / "heartbeat.db") as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        rows = conn.execute("SELECT board, task_id, action, reason, source FROM journal").fetchall()
    assert {"journal", "action_counts", "questions"} <= tables
    assert rows == [("default", "t1", "reclaim", "stale_running", "table")]


def test_store_keeps_quotes_in_values_as_data(hb_env):
    from heartbeat.store import Store

    store = Store(hb_env.state / "heartbeat.db")
    store.journal("default", "t'1", "nudge", "x'); DELETE FROM journal; --", "table")

    assert store.journal_rows() == 1


class _NoBareHeartbeat:
    """A live Hermes has no repo root on sys.path: a bare ``import heartbeat`` finds nothing."""

    def find_spec(self, name, path=None, target=None):
        if name == "heartbeat" or name.startswith("heartbeat."):
            raise ModuleNotFoundError("No module named %r" % name, name=name)
        return None


def test_plugin_loaded_as_hermes_plugins_heartbeat_runs_install_status_and_tick(hb_env, monkeypatch):
    from cron.jobs import use_cron_store
    from kh_contract_harness import Surface

    plugin_dir = Path(__file__).resolve().parents[2] / "heartbeat"
    for mod in [m for m in sys.modules if m == "heartbeat" or m.startswith("heartbeat.")]:
        monkeypatch.delitem(sys.modules, mod)
    monkeypatch.setattr(sys, "meta_path", [_NoBareHeartbeat(), *sys.meta_path])
    namespace = types.ModuleType("hermes_plugins")
    namespace.__path__ = []
    monkeypatch.setitem(sys.modules, "hermes_plugins", sys.modules.get("hermes_plugins", namespace))
    name = "hermes_plugins.heartbeat"
    spec = importlib.util.spec_from_file_location(name, plugin_dir / "__init__.py",
                                                  submodule_search_locations=[str(plugin_dir)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    try:
        spec.loader.exec_module(module)
        ctx = RecordingContext()
        module.register(ctx)
        surface = Surface(ctx, None, "packaging")
        with use_cron_store(hb_env.hermes_home):
            installed = surface.cli("install")
            status = surface.cli("status")
            ticked = surface.tick()
    finally:
        for mod in [m for m in sys.modules if m.startswith(name + ".")]:
            del sys.modules[mod]

    assert "created" in installed
    assert "cron job: installed" in status
    assert ticked.strip() == ""


def _jobs(hb_env):
    from cron.jobs import list_jobs

    return list_jobs(include_disabled=True)


def test_install_keeps_a_foreign_tick_script_untouched(hb_env, load_plugin):
    from cron.jobs import use_cron_store

    script = hb_env.hermes_home / "scripts" / "heartbeat-tick.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    with use_cron_store(hb_env.hermes_home):
        out = load_plugin().cli("install")
        jobs = _jobs(hb_env)

    assert "conflict" in out
    assert script.read_text(encoding="utf-8") == "#!/bin/sh\necho mine\n"
    assert jobs == []


def test_install_keeps_a_foreign_job_named_heartbeat_untouched(hb_env, load_plugin):
    from cron.jobs import create_job, use_cron_store

    with use_cron_store(hb_env.hermes_home):
        mine = create_job("check my heart rate", "every 1h", name="heartbeat")
        out = load_plugin().cli("install")
        (job,) = _jobs(hb_env)

    assert "conflict" in out
    assert job["id"] == mine["id"] and job.get("script") is None
    assert job["schedule"] == mine["schedule"] and job["deliver"] == mine["deliver"]
    assert not (hb_env.hermes_home / "scripts" / "heartbeat-tick.sh").exists()


def test_install_deliver_list_becomes_a_comma_string(hb_env, load_plugin):
    from cron.jobs import use_cron_store

    with use_cron_store(hb_env.hermes_home):
        load_plugin({"deliver": ["telegram", " desktop ", ""]}).cli("install")
        (job,) = _jobs(hb_env)

    assert job["deliver"] == "telegram,desktop"


def test_install_disabled_by_the_probe_writes_nothing(hb_env, load_plugin, monkeypatch):
    import cron.jobs as jobs
    from cron.jobs import use_cron_store

    monkeypatch.setattr(jobs, "update_job", lambda job_id: None)
    with use_cron_store(hb_env.hermes_home):
        out = load_plugin().cli("install")
        found = _jobs(hb_env)

    assert "update_job" in out and "install" in out
    assert found == []
    assert not (hb_env.hermes_home / "scripts" / "heartbeat-tick.sh").exists()


def test_install_after_pause_leaves_the_job_runnable(hb_env, load_plugin):
    from cron.jobs import is_job_runnable, pause_job, use_cron_store

    surface = load_plugin()
    with use_cron_store(hb_env.hermes_home):
        surface.cli("install")
        (job,) = _jobs(hb_env)
        pause_job(job["id"], reason="manual")
        surface.cli("install")
        (job,) = _jobs(hb_env)

    assert is_job_runnable(job)


def test_install_under_a_named_profile_writes_nothing(hb_env, load_plugin, monkeypatch):
    from cron.jobs import use_cron_store

    (hb_env.hermes_home / "config.yaml").write_text("{}\n", encoding="utf-8")
    coder = hb_env.hermes_home / "profiles" / "coder"
    coder.mkdir(parents=True)
    (coder / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(coder))
    with use_cron_store(coder):
        out = load_plugin().cli("install")
        found = _jobs(hb_env)

    assert "main profile" in out
    assert found == []
    assert not (coder / "scripts").exists()
