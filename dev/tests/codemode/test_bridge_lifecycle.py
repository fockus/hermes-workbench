"""Bridge lifecycle (hardening G8): a call abandoned while it ran latches the bridge, every worker
exit publishes an outcome, stock per-tool deadline floors apply, approval time is excluded per
segment, and a retiring worker leaves no interrupt bit on its thread id. Real Monty, the real
bridge, planner and ``handle_function_call``; tool handlers are registry entries."""

import json
import threading
import time
from types import SimpleNamespace

import pytest


@pytest.fixture
def tools(hermes, monkeypatch):
    from tools.registry import registry

    added = []

    def add(name, handler, floor=None):
        schema = {"name": name, "description": "lifecycle %s" % name,
                  "parameters": {"type": "object", "properties": {}, "required": []}}
        registry.register(name=name, toolset="cm-life", schema=schema, handler=handler,
                          description=schema["description"])
        if floor is not None:
            monkeypatch.setattr(registry.get_entry(name), "deadline_floor", floor)
        added.append(name)

    yield SimpleNamespace(add=add)
    for name in added:
        registry.deregister(name)


@pytest.fixture
def executor(monty, tools):
    from codemode import executor as ex
    from codemode import sdk
    from tools.registry import registry

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(registry.get_all_entries(), {}, {}))
    yield runner
    runner.close()


def timeout(monkeypatch, seconds):
    from codemode import bridge

    monkeypatch.setattr(bridge, "_call_timeout", lambda sequential: seconds)


def test_bridge_after_an_uncertain_completion_a_queued_edit_never_enters_its_handler(executor, tools, monkeypatch):
    from codemode.bridge import Bridge

    entered, release = [], threading.Event()

    def slow(args, **kw):
        entered.append(("slow", time.monotonic()))
        release.wait(5)
        return json.dumps({"ok": 1})

    tools.add("cm_life_slow", slow)
    tools.add("cm_life_edit", lambda args, **kw: entered.append(("edit", time.monotonic())) or json.dumps({"ok": 2}))
    timeout(monkeypatch, 0.3)
    code = ("try:\n    await tools.cm_life_slow()\nexcept Exception as e:\n    first = str(e)\n"
            "try:\n    await tools.cm_life_edit()\n    second = 'ran'\nexcept Exception as e:\n    second = str(e)\n"
            "[first, second]")
    try:
        out = executor.run("life-1", code, Bridge("life-1"))
    finally:
        release.set()

    assert [name for name, _ in entered] == ["slow"]
    assert "abandoned" in out.value[0] and "not started" in out.value[1]


def test_bridge_a_keyboard_interrupt_in_a_call_under_a_disabled_deadline_still_returns(executor, tools, monkeypatch):
    from codemode.bridge import Bridge

    def interrupted(args, **kw):
        raise KeyboardInterrupt("stop")

    tools.add("cm_life_kbd", interrupted)
    timeout(monkeypatch, None)
    box = SimpleNamespace(out=None)
    worker = threading.Thread(target=lambda: setattr(box, "out", executor.run(
        "life-2", "try:\n    await tools.cm_life_kbd()\nexcept Exception as e:\n    r = str(e)\nr", Bridge("life-2"))),
        daemon=True)

    worker.start()
    worker.join(10)

    assert not worker.is_alive() and box.out is not None and "cm_life_kbd" in str(box.out.value)


def test_bridge_a_tools_declared_deadline_floor_raises_the_wait(executor, tools, monkeypatch):
    from codemode.bridge import Bridge

    tools.add("cm_life_floor", lambda args, **kw: time.sleep(0.6) or json.dumps({"ok": 3}), floor=lambda args: 30.0)
    timeout(monkeypatch, 0.2)

    out = executor.run("life-3", '(await tools.cm_life_floor())["ok"]', Bridge("life-3"))

    assert (out.error, out.value) == (None, 3)


def test_bridge_approval_time_of_one_segment_is_not_excluded_again_in_the_next(executor, tools, monkeypatch):
    from codemode import bridge as br

    class Gate:  # the stock gate's human-wait clock: 5 s of approvals before the second segment
        def __init__(self):
            self.seconds = 0.0

        def excluded_seconds(self):
            return self.seconds

    gate = Gate()

    def first(args, **kw):
        gate.seconds = 5.0
        return json.dumps({"ok": 1})

    tools.add("cm_life_a", first)
    tools.add("cm_life_b", lambda args, **kw: time.sleep(1.0) or json.dumps({"ok": 2}))
    timeout(monkeypatch, 0.4)
    bridge = br.Bridge("life-4")
    bridge.policy.gate = gate
    code = ("await tools.cm_life_a()\ntry:\n    await tools.cm_life_b()\n    r = 'finished'\n"
            "except Exception as e:\n    r = str(e)\nr")

    out = executor.run("life-4", code, bridge)

    assert "abandoned" in out.value  # the 5 s of segment one did not lengthen segment two


def test_bridge_a_retiring_worker_clears_its_interrupt_bit(executor, tools, monkeypatch):
    from codemode.bridge import Bridge
    from tools.interrupt import is_thread_interrupted

    tids, release = [], threading.Event()

    def held(args, **kw):
        tids.append(threading.get_ident())
        release.wait(5)
        return json.dumps({"ok": 1})

    tools.add("cm_life_held", held)
    timeout(monkeypatch, 0.2)
    try:
        executor.run("life-5", "try:\n    await tools.cm_life_held()\nexcept Exception:\n    pass\n1", Bridge("life-5"))
        marked = is_thread_interrupted(tids[0])  # the bridge stopped waiting and raised the bit
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and is_thread_interrupted(tids[0]):
        time.sleep(0.02)

    assert marked and not is_thread_interrupted(tids[0])


def test_bridge_a_tools_registered_transport_timeout_raises_the_wait(executor, tools, monkeypatch):
    """D2 Astra r1 #4: stock lengthens a sequential call's deadline to the tool's registered
    ``execution_timeout`` (an MCP server's configured timeout); a nested call gets the same."""
    from codemode.bridge import Bridge
    from tools.registry import registry

    tools.add("cm_life_mcp", lambda args, **kw: time.sleep(0.6) or json.dumps({"ok": 4}))
    monkeypatch.setattr(registry.get_entry("cm_life_mcp"), "execution_timeout", 30.0)
    timeout(monkeypatch, 0.2)

    out = executor.run("life-6", '(await tools.cm_life_mcp())["ok"]', Bridge("life-6"))

    assert (out.error, out.value) == (None, 4)


def test_bridge_a_stop_signals_a_call_still_held_before_its_dispatch(executor, tools, monkeypatch):
    """D2 Astra r1 #3: a call held in a pre-dispatch hook (never marked started) that polls Hermes's
    interrupt bit is told to stop when the bridge stops waiting, so its worker does not live on."""
    from codemode.bridge import Bridge
    from tools.interrupt import is_interrupted

    tools.add("cm_life_pre", lambda args, **kw: json.dumps({"ok": 5}))
    bridge, left = Bridge("life-7"), threading.Event()

    def held(name, target, args, ids, stopped, began):  # a hook waiting for the user, never dispatching
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not is_interrupted():
            time.sleep(0.02)
        left.set()
        return RuntimeError("held")

    monkeypatch.setattr(bridge.policy, "call", held)
    timeout(monkeypatch, 0.2)

    executor.run("life-7", "try:\n    await tools.cm_life_pre()\nexcept Exception:\n    pass\n1", bridge)

    assert left.wait(2)
