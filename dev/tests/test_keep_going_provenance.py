"""Which turns are the person's, read from the metadata Hermes puts on the turn (Astra review round 1,
keep-going runs.py:38).

Background-process heartbeats, watch matches and completions, async-delegation results, internal
gateway events and goal/kanban continuations are runtime turns: they never lift a watchdog stop nor
restart the 24 h task clock. A human turn that carries only an image is the person's.

The notices are built by Hermes's own formatters and staged as Hermes stages them: the CLI's
``_chat_stage_user_message`` (TimelineNotification metadata) and the agent's ``_stage_turn_user_message``
with the gateway's ``display_kind_for_event`` for an internal event. The plugin runs on the shared host.
"""
from types import SimpleNamespace

import pytest
import kg_host
from kg_host import HOUR, blocked, fail_repeatedly, turn

env = kg_host.env  # the shared fixture

HEARTBEAT = {"type": "heartbeat", "session_id": "proc_1", "seq": 2, "elapsed": 90, "interval": 60,
             "command": "pytest -x", "output": "....F"}
WATCH = {"type": "watch_match", "session_id": "proc_1", "pattern": "ERROR", "command": "tail -f app.log",
         "output": "ERROR boom"}
COMPLETION = {"type": "completion", "session_id": "proc_1", "command": "make", "exit_code": 2, "output": "fail"}
DELEGATION = {"type": "async_delegation", "delegation_id": "d1", "status": "completed", "summary": "done",
              "goal": "port the parser"}


def cli_row(notice):
    """The user row the CLI stages for a queued notification (stock ``_chat_stage_user_message``)."""
    from hermes_cli.cli_chat_turn_mixin import CLIChatTurnMixin

    cli = SimpleNamespace(conversation_history=[])
    CLIChatTurnMixin._chat_stage_user_message(cli, SimpleNamespace(_session_persist_lock=None,
                                                                   _session_messages=None), notice)
    return cli.conversation_history[-1]


def heartbeat():
    from tools.process_registry_notifications import (HEARTBEAT_DISPLAY_KIND, TimelineNotification,
                                                      format_process_notification, heartbeat_display_text)
    return cli_row(TimelineNotification(format_process_notification(HEARTBEAT), heartbeat_display_text(HEARTBEAT),
                                        HEARTBEAT_DISPLAY_KIND))


def watch_match():
    from tools.process_registry_notifications import format_process_notification
    return cli_row(format_process_notification(WATCH))


def completion():
    from tools.process_registry_notifications import (PROCESS_COMPLETE_DISPLAY_KIND, TimelineNotification,
                                                      format_process_notification, process_completion_display_text)
    return cli_row(TimelineNotification(format_process_notification(COMPLETION),
                                        process_completion_display_text([COMPLETION]), PROCESS_COMPLETE_DISPLAY_KIND))


def delegation():
    from tools.process_registry_notifications import TimelineNotification, format_process_notification
    return cli_row(TimelineNotification.for_delegation(format_process_notification(DELEGATION), DELEGATION))


def gateway_internal_event():
    """A self-injected gateway event whose text has no bracketed header: only its row kind tells."""
    from agent.turn_context import _stage_turn_user_message
    from gateway.platforms.event import MessageEvent
    from gateway.response_filters import display_kind_for_event, display_metadata_for_event

    event = MessageEvent(text="Build finished on the CI runner", internal=True)
    row, _ = _stage_turn_user_message(SimpleNamespace(_pending_cli_user_message=None), event.text, None, None, None,
                                      display_kind_for_event(event), display_metadata_for_event(event) or None)
    return row


def goal_continuation():
    from hermes_cli.goals import CONTINUATION_PROMPT_TEMPLATE
    return {"role": "user", "content": CONTINUATION_PROMPT_TEMPLATE.format(goal="ship the parser")}


def kanban_continuation():
    from hermes_cli.goals import KANBAN_GOAL_CONTINUATION_TEMPLATE
    return {"role": "user", "content": KANBAN_GOAL_CONTINUATION_TEMPLATE.format(reason="tests still fail")}


RUNTIME_TURNS = {"heartbeat": heartbeat, "watch-match": watch_match, "completion": completion,
                 "async-delegation": delegation, "gateway-internal-event": gateway_internal_event,
                 "goal-continuation": goal_continuation, "kanban-continuation": kanban_continuation}


def admit(host, row, history=()):
    return turn(host, row["content"], conversation_history=[*history, row])


def stopped(env):
    host = env.start()
    turn(host, "fix the parser", conversation_history=[{"role": "user", "content": "fix the parser"}])
    fail_repeatedly(host, 9)
    assert blocked(host)
    return host


@pytest.mark.parametrize("make", list(RUNTIME_TURNS.values()), ids=list(RUNTIME_TURNS))
def test_a_runtime_turn_built_by_hermes_never_lifts_a_stop(env, make):
    host = stopped(env)

    admit(host, make())

    assert blocked(host), "a runtime turn is not the person's"


def test_a_heartbeat_does_not_restart_the_task_clock(env):
    host = env.start(stuck_seconds=10 * HOUR)
    turn(host, "port the module", conversation_history=[{"role": "user", "content": "port the module"}])
    env.now[0] += 23.5 * HOUR
    host = env.start(stuck_seconds=10 * HOUR)  # a restart: only the stored start remains

    admit(host, heartbeat())
    host.fire("post_tool_call", tool_name="write_file", args={"path": "a.py"}, session_id="s1",
              result='{"success": true}')
    env.now[0] += 0.6 * HOUR
    host.fire("pre_api_request", session_id="s1", api_call_count=2)

    assert blocked(host), "the 24 h total still counts from the first message"


def test_an_image_only_human_turn_lifts_a_stop(env):
    host = stopped(env)
    image = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]

    admit(host, {"role": "user", "content": image, "timestamp": 1.0})

    assert not blocked(host), "the person sent a screenshot"


def test_a_typed_message_after_a_notice_lifts_a_stop(env):
    host = stopped(env)
    notice = heartbeat()

    admit(host, {"role": "user", "content": "try the other approach"}, history=[notice])

    assert not blocked(host), "only the turn's own row decides"
