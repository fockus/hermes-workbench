"""keep-going watchdog runs across turns and restarts (REQ-019, REQ-020, REQ-021; verifier fix cycle 1).

- Only a genuine user message clears a stopped run and restarts the 24 h task total; delegation
  notices, cron, kanban and keep-going's own turns do not.
- The 24 h total survives a restart through a 0600 state file under ``$HERMES_HOME/keep-going/``.
- The checkpoint continuation says whether the handoff was written; a stuck report names the path.

The real plugin runs against a host shaped like Hermes's PluginContext. Fakes: the Hermes config read
(run budget), the clock, and ``HERMES_HOME`` set in-process to a temp dir.
"""
import json
import stat

import pytest
import kg_host
from kg_host import HOUR, blocked, fail_repeatedly, turn

env = kg_host.env  # the shared fixture

NOT_GENUINE = {
    "delegation": ("[ASYNC DELEGATION BATCH COMPLETE — d1]\nall 3 tasks done", {}),
    "keep-going": ("[keep-going] Your todo list still has open items:\n- [ ] fix", {}),
    "cron": ("Run the nightly report", {"platform": "cron"}),
    "kanban-nudge": ("[System: the previous turn ended UNFINISHED — retry]", {}),
}


@pytest.mark.parametrize("message, kwargs", list(NOT_GENUINE.values()), ids=list(NOT_GENUINE))
def test_only_a_genuine_user_message_clears_a_stopped_run(env, message, kwargs):
    host = env.start()
    turn(host, "fix the parser")
    fail_repeatedly(host, 9)
    assert blocked(host)

    turn(host, message, **kwargs)
    assert blocked(host), "a runtime turn does not lift the stop"

    turn(host, "try the other approach")
    assert not blocked(host)


def test_a_kanban_workers_injected_turn_does_not_clear_its_stop(env, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t-42")
    host = env.start(stuck_turns=3)
    turn(host, "work the card")
    fail_repeatedly(host, 4)
    assert blocked(host)

    turn(host, "Continue working on the card")

    assert blocked(host), "every turn of a kanban worker comes from kanban"


def test_the_24h_total_survives_a_restart_and_a_delegation_notice(env):
    host = env.start(stuck_seconds=10 * HOUR)
    turn(host, "port the module")
    state = env.home / "keep-going"
    files = list(state.iterdir())
    assert len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert stat.S_IMODE(state.stat().st_mode) == 0o700

    env.now[0] += 23.5 * HOUR
    host = env.start(stuck_seconds=10 * HOUR)  # the gateway restarted; module state is gone
    turn(host, "[ASYNC DELEGATION BATCH COMPLETE — d1]\nresults are in")
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1", result='{"success": true}')
    env.now[0] += 0.6 * HOUR
    host.fire("pre_api_request", session_id="s1", api_call_count=2)

    assert blocked(host), "24 h after the task's first message, across the restart"
    assert "24.1 h in total" in host.fire("pre_tool_call", tool_name="x", args={}, session_id="s1")[0]["message"]


def test_without_the_watchdog_no_state_is_written(env):
    host = env.start(watchdog=False)

    turn(host, "port the module")

    assert not (env.home / "keep-going").exists()


@pytest.mark.parametrize("script, written", [(None, False), ("exit 3", False), ("exit 0", True)],
                         ids=["missing", "failing", "succeeding"])
def test_the_checkpoint_continuation_says_whether_the_handoff_was_written(env, tmp_path, script, written):
    path = tmp_path / "handoff.sh"
    if script:
        path.write_text("#!/usr/bin/env bash\n%s\n" % script)
    host = env.start(budget=100.0, handoff_script=str(path))
    turn(host, "long task")
    env.now[0] += 85
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1", result='{"success": true}')
    host.fire("pre_api_request", session_id="s1", api_call_count=2)
    host.fire("post_llm_call", session_id="s1", assistant_response="Wrapping up this run.")

    (message,) = host.injected
    assert ("handoff was written" in message) is written
    assert ("handoff was NOT written" in message) is not written


def test_a_stuck_report_names_the_path_of_the_stuck_call(env):
    host = env.start()
    turn(host, "fix the parser")

    fail_repeatedly(host, 9, tool="patch", args={"path": "src/parser.py", "old_string": "a", "new_string": "b"},
                    result='{"success": false, "error": "old_string not found"}')

    report = host.fire("pre_tool_call", tool_name="patch", args={}, session_id="s1")[0]["message"]
    assert "src/parser.py" in report and "old_string not found" in report


def test_state_file_entries_are_json_keyed_by_session(env):
    host = env.start()
    turn(host, "port the module", session="sess-9")

    (file,) = list((env.home / "keep-going").iterdir())
    assert "session:sess-9" in json.loads(file.read_text())


# --- State folder safety (Astra review round 1, blocker 3) -----------------------------------------

def test_a_linked_state_folder_is_refused_and_nothing_is_written_through_it(env, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    env.home.mkdir(parents=True)
    (env.home / "keep-going").symlink_to(target, target_is_directory=True)
    host = env.start(stuck_turns=3)

    turn(host, "port the module")
    fail_repeatedly(host, 4)

    assert list(target.iterdir()) == [], "nothing written through the link"
    assert blocked(host), "the watchdog still runs on its in-memory clock"


def test_a_linked_state_file_is_neither_read_nor_written_through(env, tmp_path):
    import hashlib

    victim = tmp_path / "victim.json"
    victim.write_text(json.dumps({"session:s1": 1.0}))
    folder = env.home / "keep-going"
    folder.mkdir(parents=True, mode=0o700)
    (folder / (hashlib.sha1(b"session:s1").hexdigest()[:20] + ".json")).symlink_to(victim)
    host = env.start(stuck_seconds=10 * HOUR)

    turn(host, "[ASYNC DELEGATION BATCH COMPLETE — d1]\nresults")  # a restart reads the stored start back
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1", result='{"success": true}')
    host.fire("pre_api_request", session_id="s1", api_call_count=2)

    assert not blocked(host), "the linked file's start (24 h+ ago) is not read"
    assert json.loads(victim.read_text()) == {"session:s1": 1.0}, "the link's target is not written"


def test_cleanup_removes_only_old_state_files_of_keep_going(env):
    import os

    folder = env.home / "keep-going"
    folder.mkdir(parents=True, mode=0o700)
    old = env.now[0] - 30 * 86400
    for name in ("0123456789abcdef0123.json", "notes.json", "README.md"):
        (folder / name).write_text("{}")
        os.utime(folder / name, (old, old))
    host = env.start()

    turn(host, "port the module")

    names = sorted(p.name for p in folder.iterdir())
    assert "0123456789abcdef0123.json" not in names, "an old state file goes"
    assert {"notes.json", "README.md"} <= set(names), "files keep-going did not write stay"


def test_retention_never_removes_a_stopped_task_record(env):
    """Astra round 2 (runs.py:139): only a genuine message or explicit lifecycle clears a stop."""
    import hashlib
    import os

    folder = env.home / "keep-going"
    folder.mkdir(parents=True, mode=0o700)
    old = env.now[0] - 30 * 86400
    stopped, idle = (hashlib.sha1(key.encode()).hexdigest()[:20] + ".json" for key in ("session:s-old", "session:s-idle"))
    (folder / stopped).write_text(json.dumps({"session:s-old": {"started": old, "stopped": "Stopped as stuck"}}))
    (folder / idle).write_text(json.dumps({"session:s-idle": {"started": old, "stopped": None}}))
    for name in (stopped, idle):
        os.utime(folder / name, (old, old))
    host = env.start()

    turn(host, "port the module")

    names = {p.name for p in folder.iterdir()}
    assert stopped in names and idle not in names


def test_a_fifo_in_place_of_a_state_file_does_not_block_admission(env):
    import hashlib
    import os
    import threading

    folder = env.home / "keep-going"
    folder.mkdir(parents=True, mode=0o700)
    os.mkfifo(folder / (hashlib.sha1(b"session:s1").hexdigest()[:20] + ".json"), 0o600)
    host = env.start()
    done = []
    worker = threading.Thread(target=lambda: done.append(host.fire("pre_llm_call", session_id="s1",
                                                                   user_message=NOT_GENUINE["delegation"][0])),
                              daemon=True)  # a runtime turn after a restart reads the stored state
    worker.start()
    worker.join(5)

    assert done, "admission returned without blocking on the FIFO"
