"""judge-C KG2 and KG3 (watchdog on): one cycle-safe ancestry lookup for a delegated child's admission and
its tools, a rotated child stays a child, and only the matching continuation token is consumed.

The plugin runs on the shared host (``kg_host``); fakes: the clock, the run budget, ``HERMES_HOME``.
"""
import json

import kg_host
from kg_host import blocked, fail_repeatedly, turn, vetoed

env = kg_host.env  # the shared fixture

TODO = json.dumps({"todos": [{"id": "1", "content": "port the parser", "status": "in_progress"}], "revision": 1})
NOTICE = "[ASYNC DELEGATION COMPLETE — d1]\nresults are in"


def stopped_owner(env):
    host = env.start()
    turn(host, "fix the parser")
    fail_repeatedly(host, 9)
    assert blocked(host)
    return host


def test_a_newly_admitted_child_of_a_stopped_owner_is_vetoed_before_its_first_request(env):
    host = stopped_owner(env)

    assert vetoed(turn(host, "sub-task: read the lexer", session="c1", parent_session_id="s1"))
    assert blocked(host, "c1")


def test_a_child_deeper_than_eight_delegations_is_still_stopped_with_its_owner(env):
    host = stopped_owner(env)
    parent = "s1"
    for depth in range(12):
        turn(host, "sub-task %d" % depth, session="c%d" % depth, parent_session_id=parent)
        parent = "c%d" % depth

    assert blocked(host, "c11")


def test_a_cycle_in_the_delegation_records_ends_the_lookup(env):
    host = env.start()
    turn(host, "a", session="a", parent_session_id="b")
    turn(host, "b", session="b", parent_session_id="a")

    assert not blocked(host, "a")


def test_a_rotated_child_with_open_todos_is_not_kept_going(env):
    host = env.start()
    turn(host, "sub-task", session="c1", parent_session_id="s1")
    host.fire("post_compaction", session_id="c2", old_session_id="c1", kind="summarize", reason="pre_api",
              before_tokens=90_000, after_tokens=20_000, messages_removed=40)
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="c2", result=TODO)
    host.fire("post_llm_call", session_id="c2", assistant_response="Status: halfway.")

    assert host.injected == [], "a delegated child is never kept going, after a rotation too"


def test_an_older_continuation_merged_into_a_notice_leaves_the_current_one_valid(env):
    host = env.start(budget=100.0, handoff_script=str(env.home / "absent.sh"))
    turn(host, "long task")
    host.fire("post_tool_call", tool_name="todo", args={}, session_id="s1", result=TODO)
    env.now[0] += 85
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1",
              result='{"success": true}')
    host.fire("pre_api_request", session_id="s1", api_call_count=2)
    host.fire("post_llm_call", session_id="s1", assistant_response="Status: halfway.")
    (current,) = host.injected
    older = "[keep-going] Continue.\n[keep-going continuation 0123456789ab]"

    turn(host, older + "\n" + NOTICE)

    assert turn(host, current) == [], "only the matching token is consumed"


def test_an_image_sent_with_a_merged_continuation_is_genuine_input_and_lifts_a_stop(env):
    host = stopped_owner(env)
    older = "[keep-going] Continue.\n[keep-going continuation 0123456789ab]"
    parts = [{"type": "text", "text": older}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]

    turn(host, parts)

    assert not blocked(host), "every content part reaches genuine(): the image is the person's input"
