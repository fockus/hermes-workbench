"""The run boundary goes through Hermes (Astra review round 1, keep-going wiring _HermesEffects / on_tool_call).

- A stop is posted to the session as it happens (``ctx.post_message``), and from then on every tool call
  of the run is refused, a delegated child's included.
- At the 80 % checkpoint the run winds down at its next tool call: tools are refused with the checkpoint
  notice, the turn is not kept going, and the continuation's new run has its tools again.
- A continuation belongs to the run that queued it: a checkpoint left over from an earlier run is never
  delivered, and a queued continuation that newer input overtook is refused (``pre_llm_call`` veto).

The plugin runs on the shared host (``kg_host``); fakes: the clock, the run budget, ``HERMES_HOME``.
"""
import json

import kg_host
from kg_host import blocked, fail_repeatedly, turn

env = kg_host.env  # the shared fixture

TODO = json.dumps({"todos": [{"id": "1", "content": "port the parser", "status": "in_progress"}], "revision": 1})


def stuck(env, **settings):
    host = env.start(**settings)
    turn(host, "fix the parser")
    fail_repeatedly(host, 9)
    return host


def past_checkpoint(env):
    """A run at 85 % of a 100-second budget that made progress: the checkpoint has fired."""
    host = env.start(budget=100.0, handoff_script=str(env.home / "absent.sh"))
    turn(host, "long task")
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1", result=TODO)
    env.now[0] += 85
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1",
              result='{"success": true}')
    host.fire("pre_api_request", session_id="s1", api_call_count=2)
    return host


def test_a_stop_is_posted_to_the_session_when_it_happens(env):
    host = stuck(env)

    (posted,) = host.posted
    assert "Stopped as stuck" in posted and "FAIL: test_parse" in posted


def test_every_later_tool_call_of_a_stopped_run_is_refused_a_childs_too(env):
    host = env.start()
    turn(host, "fix the parser")
    host.fire("pre_llm_call", session_id="child-1", user_message="read the parts", parent_session_id="s1")
    fail_repeatedly(host, 9)

    refused = [host.fire("pre_tool_call", tool_name=tool, args={}, session_id=session)
               for tool, session in (("terminal", "s1"), ("read_file", "s1"), ("terminal", "child-1"))]

    assert all(r and r[0]["action"] == "block" for r in refused), refused
    turn(host, "try the other approach")
    assert not blocked(host, session="child-1"), "the person's next message lifts it for the child too"


def test_the_checkpoint_winds_the_run_down_at_its_next_tool_call(env):
    host = past_checkpoint(env)

    (block,) = host.fire("pre_tool_call", tool_name="write_file", args={}, session_id="s1")
    assert block["action"] == "block" and "checkpoint" in block["message"]
    assert host.fire("pre_verify", session_id="s1", final_response="Working.", changed_paths=["a.py"]) == [], \
        "the turn is not kept going past the checkpoint"
    host.fire("post_llm_call", session_id="s1", assistant_response="Status: halfway.")
    (continuation,) = host.injected

    turn(host, continuation)

    assert not blocked(host), "the new run has its tools"


def test_a_checkpoint_left_by_an_earlier_run_is_never_delivered(env):
    host = past_checkpoint(env)
    host.fire("post_llm_call", session_id="s1", assistant_response="Shall I go on with the parser?")
    assert host.injected == [], "a question ends the turn without a continuation"

    turn(host, "yes, but first fix the lexer")
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1", result=json.dumps({"todos": []}))
    host.fire("post_llm_call", session_id="s1", assistant_response="The lexer is fixed.")

    assert host.injected == [], "the earlier run's checkpoint does not follow this run"
    assert not blocked(host)


def test_a_continuation_overtaken_by_newer_input_is_refused(env):
    host = past_checkpoint(env)
    host.fire("post_llm_call", session_id="s1", assistant_response="Status: halfway.")
    (continuation,) = host.injected
    turn(host, "stop the port, write the release notes instead")
    host.fire("post_llm_call", session_id="s1", assistant_response="Writing them.")

    (veto,) = turn(host, continuation)

    assert veto["action"] == "block" and veto["message"]


def test_the_current_continuation_is_admitted(env):
    host = past_checkpoint(env)
    host.fire("post_llm_call", session_id="s1", assistant_response="Status: halfway.")
    (continuation,) = host.injected

    assert turn(host, continuation) == []
