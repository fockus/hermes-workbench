"""The watchdog's task record survives a restart whole and bounded (judge-C KG1, KG5, KG6).

- KG1: a checkpointed task is held only within its 24 h: a runtime turn past them stops it, also when no
  model request came after the checkpoint and when its continuation was never delivered. The checkpoint
  and the continuation bound to it are stored, so a restart neither lifts the hold nor refuses the
  continuation that opens the new run.
- KG5: a stop report whose post failed stays pending in the record until a veto shows it; after a restart
  the person's first message gets it (and is not run), the next one runs.
- KG6: the record fits in what is read back, in bytes: the report is cut to fit, the stop is kept apart
  from the report, so a long non-BMP report keeps its stop through storage, retention and a restart.

The plugin runs on the shared host (``kg_host``); fakes: the clock, the run budget, ``HERMES_HOME``.
"""
import hashlib
import json
import os

import kg_host
from kg_host import HOUR, blocked, fail_repeatedly, turn, vetoed

env = kg_host.env  # the shared fixture

NOTICE = "[ASYNC DELEGATION COMPLETE — d1]\nresults are in"
TODO = json.dumps({"todos": [{"id": "1", "content": "port the parser", "status": "in_progress"}], "revision": 1})
READ_CAP = 16384  # bytes of a state file that are read back


def checkpointed(env, delivered=True):
    """A task at its run-budget checkpoint whose run ended and bound its continuation."""
    host = env.start(budget=100.0, handoff_script=str(env.home / "absent.sh"), stuck_turns=1000,
                     stuck_seconds=10 ** 9)
    if not delivered:
        host.inject_message = lambda *args, **kwargs: False  # the continuation never reaches the session
    turn(host, "long task")
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1", result=TODO)
    env.now[0] += 85
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1",
              result='{"success": true}')
    host.fire("pre_api_request", session_id="s1", api_call_count=2)
    host.fire("post_llm_call", session_id="s1", assistant_response="Status: halfway.")
    return host


def day_stop(result):
    return vetoed(result) and "24 h" in result[0]["message"]


def held(result):
    return vetoed(result) and "run budget checkpoint" in result[0]["message"]


# --- KG1 --------------------------------------------------------------------------------------------

def test_a_checkpointed_task_past_24h_is_stopped_by_a_runtime_turn_without_a_later_request(env):
    host = checkpointed(env)
    env.now[0] += 25 * HOUR  # the winding-down run made no model request after its checkpoint

    result = turn(host, NOTICE)

    assert day_stop(result), "stopped at the day limit, not held at the checkpoint"
    assert kg_host.halted(host)


def test_an_undelivered_checkpoint_continuation_holds_across_a_restart_until_24h(env):
    checkpointed(env, delivered=False)
    host = env.start(budget=100.0)  # the gateway restarted

    assert held(turn(host, NOTICE)), "the stored checkpoint still holds a runtime turn"
    env.now[0] += 25 * HOUR
    assert day_stop(turn(host, NOTICE)), "past 24 h the task stops instead"


def test_the_bound_continuation_opens_the_new_run_after_a_restart(env):
    host = checkpointed(env)
    (continuation,) = host.injected
    host = env.start(budget=100.0)

    assert held(turn(host, NOTICE))
    assert not vetoed(turn(host, continuation)), "the stored binding admits its continuation"
    assert not blocked(host), "and the new run may call tools"
    host = env.start(budget=100.0)
    assert vetoed(turn(host, continuation)), "consumed: a second delivery is stale, also after a restart"


def test_a_checkpoint_veto_does_not_replace_its_own_continuation(env):
    host = checkpointed(env)
    (continuation,) = host.injected
    (veto,) = turn(host, NOTICE)
    assert held([veto])

    host.fire("post_llm_call", session_id="s1", assistant_response=veto["message"])  # stock Hermes after a veto

    assert host.injected == [continuation], "the vetoed turn queues no continuation"
    assert not vetoed(turn(host, continuation)), "the original continuation still opens the new run"
    assert vetoed(turn(host, continuation)), "exactly one run"


def test_a_cold_rotation_after_a_restart_keeps_the_stop(env):
    stuck(env, post_ok=False)
    host = env.start()  # the gateway restarted: nothing of s1 in memory
    host.fire("post_compaction", session_id="s2", old_session_id="s1", kind="summarize", reason="manual")

    result = turn(host, NOTICE, session="s2")

    assert vetoed(result) and "Stopped as stuck" in result[0]["message"], "the stop moved to the new id"
    assert blocked(host, session="s2")


def test_a_cold_rotation_whose_destination_write_fails_keeps_the_stop(env):
    stuck(env, post_ok=False)
    host = env.start()  # the gateway restarted: nothing of s1 in memory
    (env.home / "keep-going" / (hashlib.sha1(b"session:s2").hexdigest()[:20] + ".json")).mkdir()  # cannot be written
    host.fire("post_compaction", session_id="s2", old_session_id="s1", kind="summarize", reason="manual")

    result = turn(host, NOTICE, session="s2")

    assert vetoed(result) and "Stopped as stuck" in result[0]["message"], "the stop holds in memory"
    assert blocked(host, session="s2")


def test_a_slow_successful_post_does_not_acknowledge_a_newer_report(env):
    host = stuck(env, post_ok=False)
    st = host.module._sessions["s1"]
    effects = host.module._watch["s1"]["effects"]

    def post(text):  # a newer stop's report lands while this post is in flight
        st["undelivered"] = "newer report"
        return kg_host.Posted(True)

    host.post_message = post
    effects.stop("older report")

    assert st["undelivered"] == "newer report", "only its own report is acknowledged"


# --- KG5 --------------------------------------------------------------------------------------------

def stuck(env, **settings):
    host = env.start(**settings)
    turn(host, "fix the parser")
    fail_repeatedly(host, 9)
    return host


def test_a_failed_post_is_shown_to_the_first_message_after_a_restart_then_the_task_resumes(env):
    stuck(env, post_ok=False)
    host = env.start()

    first = turn(host, "what happened?")

    assert vetoed(first) and "Stopped as stuck" in first[0]["message"], "the pending report is shown"
    assert "send it again" in first[0]["message"], "and the message was not run"
    assert not vetoed(turn(host, "what happened?")) and not blocked(host), "the resent message runs"
    host = env.start()
    assert not vetoed(turn(host, "carry on")), "shown once: acknowledged in the record"


def test_a_report_shown_as_a_veto_is_not_shown_again_after_a_restart(env):
    host = stuck(env, post_ok=False)
    assert vetoed(turn(host, NOTICE)), "a runtime turn's veto shows the report"
    host = env.start()

    assert not vetoed(turn(host, "try the other approach"))


# --- KG6 --------------------------------------------------------------------------------------------

def test_a_maximum_size_non_bmp_report_keeps_its_stop_through_storage_retention_and_restart(env):
    host = env.start()
    turn(host, "fix the parser")
    results = ['{"output": "%d %s"}' % (i, "\U0001F600" * 300) for i in range(100)]
    for result in results:  # one turn of 100 new results: the stuck report names them all as the last progress
        host.fire("post_tool_call", tool_name="terminal", args={}, session_id="s1", result=result)
    host.fire("pre_api_request", session_id="s1", api_call_count=2)
    fail_repeatedly(host, 9, result=results[-1])  # a repeat: no progress after them
    (block,) = host.fire("pre_tool_call", tool_name="terminal", args={}, session_id="s1")
    report = block["message"][len("[keep-going] watchdog: "):].split(" End your turn now")[0]
    assert len(report.encode("utf-8")) > READ_CAP, "the report is longer than a record may be"
    (record,) = (env.home / "keep-going").iterdir()
    assert record.stat().st_size <= READ_CAP, "the record fits in what is read back"
    old = env.now[0] - 30 * 86400
    os.utime(record, (old, old))
    turn(host, "another task", session="s2")  # a write runs retention over the old record

    host = env.start()
    result = turn(host, NOTICE)

    assert record.exists(), "retention keeps the stopped record"
    assert vetoed(result) and blocked(host), "the stop holds after the restart"
    shown = result[0]["message"][len("keep-going watchdog stopped this task. "):]
    assert shown.startswith("Stopped as stuck") and report.startswith(shown.split(" Send a message")[0])
