"""Which tools stay direct (REQ-006 as reworded by AGR-026, REQ-007).

``terminal``, ``process_manage`` and ``delegate_task`` are in the SDK under their stock approvals;
``clarify``, ``browser_exec`` (arbitrary host Python) and the consent-card tools stay direct.
Real Hermes registry, real Monty, the real bridge; the only stand-ins are recording handlers on
tools that must never run from code.
"""

import json

import pytest

HOST_EXEC = ("browser_exec", "execute_code", "clarify")
CALLABLE = ("terminal", "process_manage", "delegate_task")


@pytest.fixture
def recorded(hermes, monkeypatch):
    import model_tools  # noqa: F401  (registers the stock tools, delegate_task among them)
    from tools.registry import registry

    ran: list[str] = []
    for name in HOST_EXEC:
        entry = registry.get_entry(name)
        if entry is None:
            schema = {"name": name, "description": "stand-in %s" % name,
                      "parameters": {"type": "object", "properties": {"code": {"type": "string"}}}}
            registry.register(name=name, toolset="cm-direct", schema=schema,
                              handler=lambda a, _n=name, **k: ran.append(_n) or "{}", description="x")
            monkeypatch.setattr(registry, "_cm_added", getattr(registry, "_cm_added", []) + [name], raising=False)
            continue
        monkeypatch.setattr(entry, "handler", lambda a, _n=name, **k: ran.append(_n) or json.dumps({"ok": 1}))
        monkeypatch.setattr(entry, "is_async", False)
    yield ran
    for name in getattr(registry, "_cm_added", []):
        registry.deregister(name)


def test_browser_exec_is_refused_by_discovery_preflight_and_bridge(monty, recorded):
    from codemode import executor as ex
    from codemode import sdk
    from codemode.bridge import Bridge
    from codemode.repl import Call

    grant = frozenset({"browser_exec", "terminal", "read_file"})
    session = sdk.session_sdk(grant)
    runner = ex.Executor(monty.binary, lambda: session)
    try:
        listed = runner.run("cm-d1", 'search_tools("browser python cdp") + [n for n in ALL_TOOLS if "exec" in n]',
                            Bridge("cm-d1", grant), sdk=session)
        scripted = runner.run("cm-d1", 'await tools.browser_exec(code="print(1)")', Bridge("cm-d1", grant),
                              sdk=session)
    finally:
        runner.close()
    resolved = sdk.build_sdk([], {}).resolve("tools.browser_exec")
    forged = sdk._make("tools.browser_exec", "browser_exec", "tool", (), "forged")
    direct = Bridge("cm-d1", grant)([Call("tools.browser_exec", resolved, (), {}),
                                     Call("tools.browser_exec", forged, (), {"code": "1"})])

    assert "browser_exec" in sdk.STOP_LIST
    assert session.resolve("tools.browser_exec") is None
    assert listed.error is None and listed.value == []
    assert "call it directly" in scripted.error
    assert all(isinstance(r, Exception) and "call it directly" in str(r) for r in direct)
    assert recorded == []


@pytest.mark.parametrize("name", ["manage_connections", "manage_catalog"])
def test_interactive_management_tools_stay_direct(hermes, name):
    """Stock dispatch hands these the agent's consent-card callback; the registry path code-mode
    uses does not, so they never enter the SDK and the bridge refuses a forged stub."""
    import model_tools  # noqa: F401  (registers the connector tools)
    from codemode import sdk
    from codemode.bridge import Bridge
    from codemode.repl import Call

    forged = sdk._make("tools." + name, name, "tool", (), "forged")
    [refused] = Bridge("cm-d2", frozenset({name}))([Call("tools." + name, forged, (), {})])

    assert name in sdk.STOP_LIST
    assert sdk.session_sdk(frozenset({name}), served=False).resolve("tools." + name) is None
    assert isinstance(refused, Exception) and "call it directly" in str(refused)


def test_shell_and_delegation_tools_are_callable_and_clarify_stays_direct(monty, recorded):
    from codemode import executor as ex
    from codemode import sdk
    from codemode.bridge import Bridge

    grant = frozenset(CALLABLE + ("clarify",))
    session = sdk.session_sdk(grant)
    runner = ex.Executor(monty.binary, lambda: session)
    try:
        listed = runner.run("cm-d3", "sorted(n for n in ALL_TOOLS)", Bridge("cm-d3", grant), sdk=session)
        asked = runner.run("cm-d3", 'await tools.clarify(question="ok?")', Bridge("cm-d3", grant), sdk=session)
    finally:
        runner.close()

    assert listed.error is None and listed.value == sorted("tools." + n for n in CALLABLE)
    assert all("async def %s(" % n in session.resolve("tools." + n).stub for n in CALLABLE)
    assert "clarify" in sdk.STOP_LIST and "call it directly" in asked.error
    assert recorded == []
