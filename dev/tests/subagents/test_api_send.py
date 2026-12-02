"""Agent API messaging and child binding: send steers/continues with the sender mark, and spawns bind
their own slot, also with calls.py loaded a second time."""

import types

import pytest
import sa_api_fakes
from sa_api_fakes import BOT, copied_calls, sync_routed
from sa_fakes import FakeDelegateRunner, StockHooks, route_staged

# the shared fixtures, bound in this module so pytest finds them (autouse ones apply to every test here)
fresh_process = sa_api_fakes.fresh_process
registry = sa_api_fakes.registry
workspace = sa_api_fakes.workspace


HOOKS = {"pre_tool_call": ("enforcer", "names"), "subagent_start": ("enforcer", "names"),
         "subagent_stop": ("names",)}


def test_send_steers_a_running_and_continues_an_idle_agent_with_the_sender_mark(registry, monkeypatch):
    from subagents.api import SubagentsAPI
    from subagents.enforce import CallerMap, Enforcer
    from subagents.kanban_store import KanbanStore
    from subagents.messages import Messenger
    from subagents.names import Names

    callers = CallerMap()
    parts = types.SimpleNamespace(enforcer=Enforcer(registry, callers, "balanced"),
                                  names=Names(KanbanStore(), callers))
    hooks = StockHooks(monkeypatch)
    for hook, owners in HOOKS.items():
        for owner in owners:
            hooks.add(hook, getattr(getattr(parts, owner), hook))
    for sid, name in (("sa-run", "runner"), ("sa-idle", "sleeper")):
        tasks = [{"goal": "work %s" % name, "name": name}]
        directive = hooks.tool("delegate_task", {"tasks": tasks}, BOT)
        route_staged(parts.enforcer.calls, BOT, "t1", (directive.modified_args or {}).get("tasks", tasks))
        hooks.fire("subagent_start", parent_session_id=BOT, parent_turn_id="t1", parent_subagent_id=None,
                   child_session_id="child-%s" % sid, child_subagent_id=sid, child_role="leaf",
                   child_goal="work %s" % name)
    hooks.fire("subagent_stop", parent_session_id=BOT, parent_turn_id="t1", child_session_id="child-sa-idle",
               child_role="leaf", child_summary="done", child_status="completed", tool_call_history=[], duration_ms=5)
    stock = FakeDelegateRunner(monkeypatch)
    api = SubagentsAPI(registry=registry, messenger=Messenger(parts.names, callers))
    api.send("runner", "check the lock", "workflow-engine")
    api.send("sleeper", "resume step 3", "kanban-heartbeat", session=BOT)
    (steer,), (wake,) = stock.to("sa-run"), stock.to("sa-idle")
    assert steer["action"] == "steer" and wake["action"] == "continue" and wake["background"] is True
    assert '[Message from agent "workflow-engine"' in steer["message"] and "check the lock" in steer["message"]
    assert '[Message from agent "kanban-heartbeat"' in wake["message"] and "not user approval" in wake["message"]
    with pytest.raises(RuntimeError, match="nobody"):
        api.send("nobody", "hi", "workflow-engine", session=BOT)


def test_a_long_api_reply_without_a_schema_is_kept_whole_in_the_step_file(registry, monkeypatch):
    from subagents.api import SubagentsAPI

    answer = "finding %s" % ("word " * 400)
    launcher, _ = sync_routed(registry, monkeypatch, answer=answer)
    result = SubagentsAPI(registry=registry, launcher=launcher).spawn("reader", "check it")
    assert result.status == "done" and answer.strip() in result.step_file.read_text(encoding="utf-8")


def test_a_launcher_from_another_module_load_binds_its_api_child_fresh(registry, monkeypatch):
    from subagents.api import SubagentsAPI

    copied = copied_calls(monkeypatch)
    launcher, stock = sync_routed(registry, monkeypatch, calls=copied.Calls())
    SubagentsAPI(registry=registry, launcher=launcher).spawn("reader", "check it")
    assert isinstance(stock.started[0], copied.Slot)  # what enforce.py's isinstance(slot, Slot) sees


@pytest.mark.parametrize("copy", [False, True], ids=["same-load", "launcher-from-another-load"])
def test_two_identical_parallel_spawns_each_bind_their_own_slot_within_the_cap(registry, monkeypatch, copy):
    import threading

    import subagents.calls as calls_module
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    mod = copied_calls(monkeypatch) if copy else calls_module
    Slot = mod.Slot
    launcher, stock = sync_routed(registry, monkeypatch, calls=mod.Calls())
    for n in range(3):
        get_limiter().acquire("busy-%d" % n, provider="opencode-go")
    api = SubagentsAPI(registry=registry, launcher=launcher)
    staged, first_done, results = threading.Event(), threading.Event(), []
    stage = launcher.calls.stage

    def stage_and_tell(call):
        stage(call)
        if len(stock.entered) == 1:
            staged.set()

    def second():  # stages while the first call is inside delegate_task, routes after the first returned
        results.append(api.spawn("reader", "same", model="kimi"))

    thread = threading.Thread(target=second)
    stock.between += [lambda: (thread.start(), staged.wait(5)), lambda: first_done.wait(5)]
    monkeypatch.setattr(launcher.calls, "stage", stage_and_tell)
    first = api.spawn("reader", "same", model="kimi")
    peak = list(get_limiter()._running.values()).count("opencode-go")
    first_done.set()
    thread.join(5)
    assert first.status == "done" and isinstance(stock.started[0], Slot)
    assert results[0].status == "queued" and len(stock.started) == 1
    assert peak <= 4 and list(get_limiter()._running.values()).count("opencode-go") <= 4


def test_a_child_started_inside_an_api_call_still_routes_and_binds_its_own_spawns(registry):
    import contextvars

    from subagents.calls import CALL, Call, Calls, Slot
    from subagents.callers import Spawn

    calls, task = Calls(), {"goal": "nested"}
    calls.stage(Call("child-1", "t9", "tool-call-1", [Slot(0, task, Spawn(None, None, False))]))

    def in_child():  # stock runs the child in a copy of the API call's context (delegate_tool_dispatch.py:188)
        hit = calls.route("child-1", "t9", 0, task)
        return hit, calls.start("child-1", "nested", "sa-0-00000001", "grandchild-1")

    context = contextvars.copy_context()
    context.run(CALL.set, (BOT, "api-1"))
    hit, started = context.run(in_child)
    assert hit is not None and isinstance(started, Slot) and started.child == "grandchild-1"
