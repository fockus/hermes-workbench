"""Astra review round 1, part 3 (track A): launch accounting through real stock delegate_task (sa_stock.delegate:
only the credential store, the child agent and the batch runner are stubbed). A child stock built and then closed
without running gives back its slot and its name; a queued launch's outcome reaches the session that asked."""

import json

import sa_stock
from sa_stock import delegate

GOAL = "Review the parser module and report every defect you find in detail"


def _free_slots():
    """How many launches the limiter still admits now (each on its own provider), released again afterwards."""
    from subagents.limiter import RUNNING, get_limiter

    limiter, taken = get_limiter(), []
    for n in range(limiter.max_running + 1):
        if limiter.acquire("probe-%d" % n, provider="probe-%d" % n) != RUNNING:
            limiter.release("probe-%d" % n)
            break
        taken.append("probe-%d" % n)
    for probe in taken:
        limiter.release(probe)
    return len(taken)


# ── launch.py:175 — a child stock built but closed when a later sibling's build failed ─────────────


def test_a_batch_whose_second_child_build_fails_frees_the_first_childs_slot_and_name(boot, monkeypatch, main):
    builds = []

    class SecondBuildFails(sa_stock._Child):
        def __init__(self, **kw):
            builds.append(kw)
            if len(builds) == 2:
                raise ValueError("the credential owner refused the second child")
            super().__init__(**kw)

    monkeypatch.setattr(sa_stock, "_Child", SecondBuildFails)
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "name": "alpha"},
                                                    {"goal": GOAL + " twice", "name": "beta"}]})

    assert len(out.sessions) == 1 and "error" in json.loads(out.result)  # stock built alpha, then closed it
    assert _free_slots() == 8
    assert h.tool("delegate_task", {"tasks": [{"goal": GOAL, "name": "alpha"}]}, "main", "t2").action != "block"


# ── launch.py:144 — a continue, a message wake and an automatic resume are counted before they run ─────


def _fill():
    from subagents.limiter import get_limiter

    for n in range(8):
        assert get_limiter().acquire("busy-%d" % n, provider="busy-%d" % n) == "running"


def _idle(h, sid="sa-0-0a0a0a0a", name="alpha"):
    h.spawn("main", GOAL, sid, name=name)
    h.stop("main", sid)
    return sid


CONTINUE = {"action": "continue", "subagent_id": "alpha", "message": "go on with the next module"}


def test_a_continue_while_the_limiter_is_full_is_refused_before_stock_rebuilds_the_child(boot):
    h = boot()
    _idle(h)
    _fill()

    directive = h.tool("delegate_task", CONTINUE, "main", "t2")

    assert directive.action == "block" and "limit" in directive.message


def test_a_continue_holds_its_slot_from_its_call_until_the_continued_child_stops(boot):
    h = boot()
    sid = _idle(h)

    assert h.tool("delegate_task", CONTINUE, "main", "t2").action != "block"
    assert _free_slots() == 7  # taken at the call: no other launch can pass it before stock rebuilds the child
    h.start("main", sid, GOAL, "t2")  # stock's subagent_start of the continued child
    assert _free_slots() == 7
    h.stop("main", sid)
    assert _free_slots() == 8


def test_a_continue_another_hook_vetoed_gives_its_slot_back_at_the_next_model_call(boot):
    h = boot()
    _idle(h)
    h.tool("delegate_task", CONTINUE, "main", "t2")  # vetoed after this plugin: stock never rebuilds the child

    h.turn("main", "what now?", "t3")

    assert _free_slots() == 8


def test_a_message_that_would_wake_an_idle_agent_while_the_limiter_is_full_is_refused(boot, monkeypatch):
    from sa_fakes import FakeDelegateRunner

    deliveries = FakeDelegateRunner(monkeypatch)
    h = boot()
    _idle(h)
    _fill()

    sent = json.loads(h.plugin_tools()["send_message"].handler({"to": "alpha", "text": "one more file"},
                                                                session_id="main"))

    assert "limit" in sent["error"] and deliveries.calls == []


def test_an_automatic_resume_is_counted_even_when_stock_starts_it_into_a_full_limiter(boot):
    from subagents.limiter import get_limiter

    h = boot()
    sid = _idle(h)
    _fill()
    h.start("main", sid, GOAL, "t9")  # stock's auto-resume scheduler: no tool call this plugin could refuse
    get_limiter().release("busy-0")

    assert _free_slots() == 0  # the resumed child still holds a slot: the freed one is not handed out twice


# ── __init__.py:69 — aliases the user remapped onto one provider are counted against that provider ──────


def test_aliases_remapped_to_one_provider_count_against_that_provider(boot, monkeypatch, isolated_home, main):
    from sa_phase1 import CFG, write_config

    remap = {alias: {"provider": "one-endpoint", "model": "m-%s" % alias} for alias in ("opus", "gpt", "kimi", "glm",
                                                                                       "haiku")}
    write_config(isolated_home, None, {**CFG, "max_concurrent_children": 8, "backends": {"subagents": {"aliases": remap}}})
    h = boot()
    out = delegate(h, monkeypatch, main, {"tasks": [{"goal": "%s %s" % (GOAL, alias), "model_alias": alias}
                                                    for alias in remap]})

    assert len(out.sessions) == 4
    assert [q["agent"] for q in json.loads(out.result)["queued"]] == ["%s haiku" % GOAL]


# ── launch.py:251 — a queued launch's joined result or refusal reaches the session that asked ──────────


def _queued_then_freed(h, monkeypatch, main, scope, delivered, fail=False, armed=None):
    """main's spawn queues (its provider is full); later a child of another session stops, in its own context."""
    import contextvars

    import hermes_cli.plugins_injection as injection
    import tools.delegate_tool as dt
    from subagents.launch import LEDGER
    from subagents.limiter import get_limiter

    def host_inject(ctx, content, role, **kw):
        if fail:
            raise RuntimeError("the gateway is gone")
        delivered.append((scope.get(), content))
        return True

    monkeypatch.setattr(injection, "inject_plugin_message", host_inject)
    for n in range(4):
        get_limiter().acquire("busy-%d" % n, provider="anthropic")
    token = scope.set(main.session_id)
    try:
        out = delegate(h, monkeypatch, main, {"tasks": [{"goal": GOAL, "name": "later"}]})
    finally:
        scope.reset(token)
    assert json.loads(out.result)["status"] == "queued"
    monkeypatch.setattr(dt, "_run_batch", lambda batch, background: json.dumps(
        {"results": [{"task_index": 0, "status": "completed", "summary": "JOINED-RESULT-TEXT"}]}))
    LEDGER.held["child-other"] = "busy-0"
    (armed if armed is not None else []).append(True)  # a veto that applies from now on
    contextvars.Context().run(lambda: (scope.set("finishing-child"), h.fire(
        "subagent_stop", parent_session_id="other", child_session_id="child-other", child_status="completed")))


def test_a_queued_launchs_notice_reaches_the_session_that_asked(boot, monkeypatch, main):
    import contextvars

    scope, delivered = contextvars.ContextVar("requesting-session", default="none"), []
    h = boot()

    _queued_then_freed(h, monkeypatch, main, scope, delivered)

    assert [(who, "spawn it again" in text) for who, text in delivered] == [("main", True)]


def test_a_refused_relaunch_frees_its_slot_even_when_the_notice_cannot_be_delivered(boot, monkeypatch, main):
    import contextvars

    scope = contextvars.ContextVar("requesting-session", default="none")
    h, armed = boot(), []
    h.stock.add("pre_tool_call", lambda tool_name="", **kw: {"action": "block", "message": "vetoed by policy"}
                if tool_name == "delegate_task" and armed else None)

    _queued_then_freed(h, monkeypatch, main, scope, [], fail=True, armed=armed)

    assert _free_slots() == 5  # three busy children remain; the refused relaunch holds nothing
