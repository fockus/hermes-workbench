"""The watchdog's run boundary fails closed (Astra review round 2, keep-going majors).

- A stopped, expired or checkpointed task gets a ``pre_llm_call`` veto: no model request at all until
  genuine user input (a checkpoint admits only the continuation bound to it, its new run). The 24 h limit
  and the stuck check keep running while a checkpointed run winds down.
- The owning run decides for its delegated children, for stops and checkpoints alike, also after a
  child's session id rotates.
- Input that is not exactly the current standalone continuation is the person's: a continuation merged
  with their text is dropped (the model is told so) and the text lifts a stop.
- The person gets the stop report itself, not the model's instruction; when ``post_message`` fails the
  report goes out as the veto of the next turn.
- Reportable events are redacted whole (the path argument included) and only a digest and an excerpt of
  each result is buffered.

The plugin runs on the shared host (``kg_host``); fakes: the clock, the run budget, ``HERMES_HOME``.
"""
import json

import kg_host
from kg_host import HOUR, blocked, fail_repeatedly, turn, vetoed

env = kg_host.env  # the shared fixture

NOTICE = "[ASYNC DELEGATION COMPLETE — d1]\nresults are in"
TODO = json.dumps({"todos": [{"id": "1", "content": "port the parser", "status": "in_progress"}], "revision": 1})
OPAQUE = "Zq9xLmP2vR7tYk4wNb8c"


def stuck(env, **settings):
    host = env.start(**settings)
    turn(host, "fix the parser")
    fail_repeatedly(host, 9)
    return host


def test_a_runtime_turn_of_a_stopped_task_is_vetoed_before_any_model_request(env):
    host = stuck(env)

    result = turn(host, NOTICE)

    assert vetoed(result) and "Stopped as stuck" in result[0]["message"]
    assert "call no more tools" not in result[0]["message"], "the person reads the report, not the model's order"


def test_a_stored_stop_vetoes_a_runtime_turn_after_a_restart(env):
    stuck(env)
    host = env.start()  # a gateway restart: a new process reads the stored stop

    assert vetoed(turn(host, NOTICE))
    assert not vetoed(turn(host, "try the other approach")), "genuine input lifts it"


def test_an_expired_task_is_vetoed_at_admission(env):
    host = env.start()
    turn(host, "a long task")
    env.now[0] += 25 * HOUR

    result = turn(host, NOTICE)

    assert vetoed(result) and "24 h" in result[0]["message"]


def checkpointed(env, **settings):
    host = env.start(budget=100.0, handoff_script=str(env.home / "absent.sh"), **settings)
    turn(host, "long task")
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1", result=TODO)
    env.now[0] += 85
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1",
              result='{"success": true}')
    host.fire("pre_api_request", session_id="s1", api_call_count=2)
    return host


def test_the_day_limit_still_stops_a_checkpointed_run_that_keeps_requesting(env):
    host = checkpointed(env, stuck_turns=1000, stuck_seconds=10 ** 9)  # only the day limit can stop it
    for _ in range(3):
        env.now[0] += 16 * HOUR
        host.fire("pre_api_request", session_id="s1", api_call_count=3)

    (block,) = host.fire("pre_tool_call", tool_name="terminal", args={}, session_id="s1")
    assert "24 h" in block["message"]


def test_a_checkpointed_task_admits_only_its_own_continuation(env):
    host = checkpointed(env)
    host.fire("post_llm_call", session_id="s1", assistant_response="Status: halfway.")
    (continuation,) = host.injected

    assert vetoed(turn(host, NOTICE)), "a notice does not start a run of a checkpointed task"
    assert not vetoed(turn(host, continuation)), "the continuation opens the new run"
    assert not blocked(host)


def test_a_childs_tools_follow_its_parents_checkpoint(env):
    host = checkpointed(env)
    host.fire("pre_llm_call", session_id="child-1", user_message="read the parts", parent_session_id="s1")

    assert blocked(host, session="child-1")


def test_a_rotated_child_keeps_its_parent(env):
    host = env.start()
    turn(host, "fix the parser")
    host.fire("pre_llm_call", session_id="child-1", user_message="read the parts", parent_session_id="s1")
    host.fire("post_compaction", session_id="child-2", old_session_id="child-1")
    fail_repeatedly(host, 9)

    assert blocked(host, session="child-2")


def test_human_text_after_a_stale_continuation_is_the_persons_input(env):
    host = checkpointed(env)
    host.fire("post_llm_call", session_id="s1", assistant_response="Status: halfway.")
    (continuation,) = host.injected
    env.now[0] += 25 * HOUR  # the winding-down run passes 24 h: the task stops before the continuation is read
    host.fire("pre_api_request", session_id="s1", api_call_count=3)
    assert kg_host.halted(host), "stopped, not only winding down at the checkpoint (judge-C KG3)"

    result = turn(host, continuation + "\n\nforget that, write the release notes")

    assert not vetoed(result) and not blocked(host), "the person's part lifts the stop"
    assert any("continuation" in str(r.get("context", "")) for r in result), "the model is told to ignore it"


def test_a_failed_post_delivers_the_report_as_the_next_turns_veto(env):
    host = stuck(env, post_ok=False)

    first = turn(host, "what happened?")

    assert vetoed(first) and "Stopped as stuck" in first[0]["message"], "a person's turn shows it once"
    assert not vetoed(turn(host, "what happened?")), "then the person's input runs"


def test_a_credential_in_the_path_argument_never_reaches_report_post_or_state(env):
    host = env.start()
    turn(host, "fix the parser")
    path = "/tmp/run?api_key=%s" % OPAQUE
    fail_repeatedly(host, 9, tool="read_file", args={"path": path})

    (block,) = host.fire("pre_tool_call", tool_name="terminal", args={}, session_id="s1")
    stored = "".join(p.read_text() for p in (env.home / "keep-going").glob("*.json"))
    assert OPAQUE not in block["message"] and OPAQUE not in "".join(host.posted) and OPAQUE not in stored


def test_only_a_digest_and_an_excerpt_of_each_result_is_buffered(env):
    host = env.start()
    turn(host, "fix the parser")
    host.fire("post_tool_call", tool_name="terminal", args={}, session_id="s1", result="z" * 100_000)

    assert all(len(r) <= 300 for r in host.module._watch["s1"]["results"])


def test_a_stale_continuation_does_not_consume_the_current_one(env):
    host = env.start()
    turn(host, "port the parser")
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1", result=TODO)
    host.fire("post_llm_call", session_id="s1", assistant_response="Part one done.")
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1",
              result=TODO.replace('"revision": 1', '"revision": 2'))
    host.fire("post_llm_call", session_id="s1", assistant_response="Part two done.")
    older, newer = host.injected

    assert vetoed(turn(host, older))
    assert not vetoed(turn(host, newer))
