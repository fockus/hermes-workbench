"""Astra review round 1, part 3 (track A), launch.py:152: queue publication under concurrency. Parents admit
their tasks into a full provider while children of other parents stop at the same instant (a barrier). Whatever
the interleaving, every launch the limiter promoted is announced to its requester exactly once and holds no slot
(round 2: it is never relaunched), every admitted one holds its slot, and every launch still queued has its payload
published: no slot is ever held by a launch nobody will start."""

import threading
from types import SimpleNamespace

GOAL = "Summarize the changelog of the last release for the team"
PARENTS, BUSY, ROUNDS = 8, 4, 30


def _round(launch, limiter_mod, calls_mod, callers_mod):
    from agent.subagent_lifecycle import bind_subagent_parent

    limiter = limiter_mod.Limiter(_NullStore())
    for n in range(BUSY):
        assert limiter.acquire("busy-%d" % n, provider="anthropic") == "running"
    calls, started, direct, refusals, lock = calls_mod.Calls(), [], [], [], threading.Lock()
    launcher = launch.Launcher(limiter, callers_mod.CallerMap(), calls)

    def record(item):
        with lock:
            started.append(item.launch_id)

    launcher._promoted = record
    barrier = threading.Barrier(PARENTS + BUSY)

    def admit(n):
        parent = SimpleNamespace(session_id="main-%d" % n, _current_turn_id="t1", provider="anthropic")
        slot = calls_mod.Slot(0, {"goal": GOAL}, callers_mod.Spawn(None, None, None))
        calls.stage(calls_mod.Call(parent.session_id, "t1", "call", [slot]))
        with bind_subagent_parent(parent):
            barrier.wait()
            try:
                launcher.admit({"goal": GOAL, "index": 0}, {"provider": "anthropic"})
            except Exception as exc:  # the route error of a queued task
                with lock:
                    refusals.append(str(exc))
            else:  # a slot freed first: admitted now, stock builds its child
                with lock:
                    direct.append(slot.lease)

    def stop(n):
        launch.LEDGER.held["child-busy-%d" % n] = "busy-%d" % n
        barrier.wait()
        launcher.subagent_stop(child_session_id="child-busy-%d" % n)

    threads = [threading.Thread(target=admit, args=(n,)) for n in range(PARENTS)]
    threads += [threading.Thread(target=stop, args=(n,)) for n in range(BUSY)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    running = {k for k in limiter._running if k.startswith("launch-")}
    queued = {launch_.agent_id for launch_ in limiter._queue}
    assert all("Queued as" in text for text in refusals) and len(refusals) + len(direct) == PARENTS
    return running, queued, (started, direct), set(launch.LEDGER.queued)


class _NullStore:
    """The board rows are not under test here (test_limiter.py covers them)."""

    def write(self, sql, params=(), board=None):
        pass

    def read(self, sql, params=()):
        return []


def test_concurrent_admissions_and_releases_never_strand_a_slot_or_start_a_launch_twice(monkeypatch, hermes):
    from subagents import callers, calls, launch, limiter

    for _ in range(ROUNDS):
        monkeypatch.setattr(launch, "LEDGER", launch.Ledger())
        running, queued, (told, direct), published = _round(launch, limiter, calls, callers)

        assert running == set(direct)  # only directly admitted launches hold a slot; promoted ones gave it on
        assert len(told) == len(set(told)) and not set(told) & running  # each promoted one is told exactly once
        assert queued == published  # each one still waiting has its payload published
        assert len(told) + len(direct) + len(queued) == PARENTS


def test_a_second_start_of_a_child_session_still_holding_a_slot_frees_the_first_slot(monkeypatch, hermes):
    # stock marks a finished child resumable before its batch fires subagent_stop, so a continue can start the
    # same child session while its first run's lease is still held (delegate_tool_registry.py:86)
    from subagents import callers, calls, launch, limiter

    monkeypatch.setattr(launch, "LEDGER", launch.Ledger())
    lim = limiter.Limiter(_NullStore())
    launcher = launch.Launcher(lim, callers.CallerMap(), calls.Calls())
    launcher.subagent_start(child_session_id="child-a", child_subagent_id="sa-1")
    assert launcher.reserve("sa-1", "main") is None  # the continue's slot, taken at its call

    launcher.subagent_start(child_session_id="child-a", child_subagent_id="sa-1")
    launcher.subagent_stop(child_session_id="child-a")  # the first run's late stop
    launcher.subagent_stop(child_session_id="child-a")  # the continued run's stop

    assert lim._running == {}  # no lease is stranded once both runs stopped


def test_a_veto_in_one_chat_keeps_the_continue_of_another_chat_with_the_same_call_id(monkeypatch, hermes):
    # provider call ids such as call_0 are unique only per session (stock agent/turn_tool_validation.py:114)
    from subagents import callers, calls, launch, limiter

    monkeypatch.setattr(launch, "LEDGER", launch.Ledger())
    lim, settled = limiter.Limiter(_NullStore()), []
    launcher = launch.Launcher(lim, callers.CallerMap(), calls.Calls(), settle=settled.append)
    cont = {"action": "continue", "subagent_id": "sa-a"}
    assert launcher.pre_tool_call("delegate_task", cont, "chat-a", "call_0") is None
    launcher.subagent_start(child_session_id="child-a", child_subagent_id="sa-a")
    assert launcher.pre_tool_call("delegate_task", {**cont, "subagent_id": "sa-c"}, "chat-a", "call_1") is None
    assert launcher.pre_tool_call("delegate_task", {**cont, "subagent_id": "sa-b"}, "chat-b", "call_1") is None

    launcher.post_tool_call("delegate_task", "chat-b", "call_1", status="blocked")
    launcher.tool_result('{"error": "refused"}', "chat-b", "call_0")

    assert [sid for sid, _, _ in launch.LEDGER.reserved.values()] == ["sa-c"]  # chat A's pending continue kept
    assert settled == [] and "child-a" in launch.LEDGER.held  # chat A's started child is not settled
    assert len(lim._running) == 2
