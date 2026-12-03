"""A run is admitted against the task's stored state (Astra review round 1, keep-going wiring on_run_start).

- A watchdog stop is stored with the task's start, so a gateway restart neither forgets the stop nor
  lets a runtime turn run tools; a genuine message clears both.
- A task already past 24 h in total is stopped when its run is admitted, before its first tool batch.
- Hermes's compaction rotates the session id (``post_compaction`` with ``old_session_id``): the task,
  its clock, its stop and the running watchdog carry over to the new id, across a restart too.

The plugin runs on the shared host (``kg_host``); fakes: the clock, the run budget, ``HERMES_HOME``.
"""
import pytest
import kg_host
from kg_host import HOUR, blocked, fail_repeatedly, turn

env = kg_host.env  # the shared fixture

NOTICE = "[ASYNC DELEGATION COMPLETE — d1]\nresults are in"


def report(host, session="s1"):
    (block,) = host.fire("pre_tool_call", tool_name="terminal", args={}, session_id=session)
    return block["message"]


def rotate(host, old="s1", new="s2"):
    """Stock ``fire_post_compaction`` for a compaction that rotated the session id."""
    host.fire("post_compaction", session_id=new, old_session_id=old, kind="summarize", reason="pre_api",
              before_tokens=90_000, after_tokens=20_000, messages_removed=40)


def test_a_stop_survives_a_restart_until_a_genuine_message(env):
    host = env.start()
    turn(host, "fix the parser")
    fail_repeatedly(host, 9)
    stop = report(host)

    host = env.start()  # the gateway restarted; module state is gone
    turn(host, NOTICE)

    assert blocked(host), "the stored stop holds for a runtime turn"
    assert report(host) == stop, "with the stored report"
    turn(host, "try the other approach")
    assert not blocked(host)
    host = env.start()
    turn(host, NOTICE)
    assert not blocked(host), "the genuine message cleared the stored stop"


@pytest.mark.parametrize("restart", [False, True], ids=["same-process", "after-restart"])
def test_an_expired_task_never_runs_its_first_tool_batch(env, restart):
    host = env.start(stuck_seconds=30 * HOUR)
    turn(host, "port the module")
    host.fire("post_llm_call", session_id="s1", assistant_response="Run one is done.")
    env.now[0] += 24.5 * HOUR
    if restart:
        host = env.start(stuck_seconds=30 * HOUR)

    turn(host, NOTICE)

    assert blocked(host), "the first tool call of the run is refused"
    assert "24.5 h in total" in report(host)


def test_a_rotated_session_keeps_its_running_watchdog(env):
    host = env.start(stuck_turns=3)
    turn(host, "fix the parser")
    fail_repeatedly(host, 2)

    rotate(host)
    fail_repeatedly(host, 3, session="s2")

    assert blocked(host, session="s2"), "the stuck run is stopped under its new id"


def test_a_stop_holds_across_the_rotation(env):
    host = env.start()
    turn(host, "fix the parser")
    fail_repeatedly(host, 9)

    rotate(host)

    assert blocked(host, session="s2")
    turn(host, NOTICE, session="s2")
    assert blocked(host, session="s2"), "a runtime turn under the new id does not lift it"


def test_the_task_clock_follows_the_rotation_across_a_restart(env):
    host = env.start(stuck_seconds=30 * HOUR)
    turn(host, "port the module")
    rotate(host)
    env.now[0] += 24.5 * HOUR

    host = env.start(stuck_seconds=30 * HOUR)
    turn(host, NOTICE, session="s2")

    assert blocked(host, session="s2"), "the task started 24.5 h ago under its first id"


def test_an_in_place_compaction_changes_nothing(env):
    host = env.start(stuck_turns=3)
    turn(host, "fix the parser")
    fail_repeatedly(host, 2)

    host.fire("post_compaction", session_id="s1", old_session_id="", kind="summarize", reason="pre_api",
              before_tokens=90_000, after_tokens=20_000, messages_removed=40)
    fail_repeatedly(host, 3)

    assert blocked(host), "the same run, still counted"
