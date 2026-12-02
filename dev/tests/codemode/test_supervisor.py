"""Worker supervision (Astra review round 1): a stop never reaches a worker that already serves
someone else, and a stop ends the worker under its wrapper. Real Monty and wrappers."""

import os
import threading
import time
from types import SimpleNamespace


ECHO = SimpleNamespace(name="cm_echo", toolset="cm-fake",
                       schema={"description": "echo", "parameters": {"type": "object", "properties": {
                           "i": {"type": "integer"}}, "required": ["i"]}})


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def dead_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and alive(pid):
        time.sleep(0.02)
    return not alive(pid)


def test_a_session_end_held_between_capture_and_signal_never_kills_the_next_sessions_worker(monty, monkeypatch):
    from codemode import executor as ex
    from codemode import repl as rp
    from codemode import sdk

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([ECHO], {}, {}), max_workers=1)
    gate, held, release, pids = threading.Event(), threading.Event(), threading.Event(), {}
    original = rp.Repl.kill

    def held_kill(self, reason):
        pids.setdefault("killed", self.pid)
        held.set()
        release.wait(10)
        return original(self, reason)

    def dispatch_a(calls):
        pids["a"] = runner._sessions["A"].repl.pid if "A" in runner._sessions else pids.get("a")
        gate.wait(10)
        return [{"i": 1} for _ in calls]

    def dispatch_b(calls):
        pids["b"] = runner._sessions["B"].repl.pid
        release.set()
        ender.join(10)
        time.sleep(0.3)  # a stale SIGKILL would land now
        return [{"i": 21} for _ in calls]

    box = SimpleNamespace()
    session_a = threading.Thread(target=lambda: setattr(box, "a", runner.run("A", "await tools.cm_echo(i=1)",
                                                                              dispatch_a)))
    ender = threading.Thread(target=lambda: runner.end_session("A"))
    try:
        session_a.start()
        deadline = time.monotonic() + 20
        while "a" not in pids and time.monotonic() < deadline:
            time.sleep(0.02)
        monkeypatch.setattr(rp.Repl, "kill", held_kill)
        ender.start()
        assert held.wait(10)
        gate.set()
        session_a.join(10)
        out_b = runner.run("B", "v = (await tools.cm_echo(i=2))['i']\nv * 2", dispatch_b)
    finally:
        release.set()
        runner.close()

    assert pids["b"] == pids["killed"] == pids["a"]  # the one worker went back to the pool and on to B
    assert out_b.error is None and out_b.value == 42


def test_supervisor_close_removes_the_launcher_folder(monty):
    from codemode import executor as ex
    from codemode import sdk

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([], {}, {}))
    folder = os.path.dirname(runner._launcher)
    mode = os.stat(folder).st_mode & 0o777
    runner.close()

    assert mode == 0o700 and not os.path.exists(folder)


def test_a_watcher_delayed_past_its_turn_never_stops_the_script(monkeypatch):
    from codemode import watchdog

    real = watchdog.threading.Thread

    class Late(real):
        def run(self):
            time.sleep(0.3)  # scheduled long after the turn finished
            super().run()

    monkeypatch.setattr(watchdog.threading, "Thread", Late)
    stops: list[str] = []
    clock = watchdog.Clock(0.05, stops.append)

    value = clock.turn(lambda: 42)
    left = clock.left  # the late watcher's join is not sandbox time
    time.sleep(0.6)

    assert value == 42 and stops == [] and not clock.fired
    assert 0.0 < left <= 0.05


def test_a_warm_up_queued_before_unload_never_opens_a_pool_after_close(monty, monkeypatch):
    from codemode import runtime as rt

    queued = []

    class Queued:
        def __init__(self, target, **kw):
            queued.append(target)

        def start(self):
            pass

    runtime = rt.Runtime(monty.binary)
    with monkeypatch.context() as patched:
        patched.setattr(rt.threading, "Thread", Queued)
        runtime.warm()
    runtime.close()

    queued[0]()  # the warm-up thread gets scheduled only now
    reply = runtime.handle({"code": "1 + 1"})

    assert not runtime.is_open
    assert "closed" in reply and "result_json" not in reply


def test_a_repl_kill_ends_its_wrapper_and_the_worker_under_it(monty):
    import subprocess

    from codemode import executor as ex
    from codemode import sdk

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk([], {}, {}))
    try:
        repl = runner._new_repl()
        worker = int(subprocess.run(["pgrep", "-P", str(repl.pid)], capture_output=True, text=True).stdout.split()[0])
        repl.kill("stopped by the test")
        gone = dead_within(worker, 5)
        repl.close()
    finally:
        runner.close()

    assert gone
