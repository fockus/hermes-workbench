import json
import queue
from types import SimpleNamespace

from harnessrunner import process
from harnessrunner.adapters import Plan
from harnessrunner.adapters.pi import PiAdapter
from harnessrunner.process import _EOF, collect


class _Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class _FakeLines:
    def __init__(self, run, clock, scheduled):
        self.run = run
        self.clock = clock
        self.scheduled = list(scheduled)
        self.served = 0

    def get(self, timeout):
        if self.run.stopped or not self.scheduled:
            return _EOF
        at, line = self.scheduled[0]
        now = self.clock.now
        if at > now + timeout:
            self.clock.now = now + timeout
            raise queue.Empty
        self.clock.now = max(now, at)
        self.scheduled.pop(0)
        self.served += 1
        return line


class _FakeRun:
    def __init__(self, clock, scheduled):
        self.spawned = 0
        self.stopped = False
        self.undelivered = False
        self.lines = _FakeLines(self, clock, scheduled)
        self.stop_calls = 0
        self.finished_grace = None

    def stop(self):
        self.stop_calls += 1
        self.stopped = True

    def finish(self, grace):
        self.finished_grace = grace
        return 0

    def stderr_tail(self):
        return ""


def _state_response(i):
    return json.dumps(
        {
            "type": "response",
            "command": "get_state",
            "id": "state-%032x" % i,
            "success": True,
            "data": {},
        }
    ).encode("utf-8")


def _collect(monkeypatch, tmp_path, scheduled):
    clock = _Clock()
    monkeypatch.setattr(process, "time", SimpleNamespace(monotonic=clock.monotonic))
    run = _FakeRun(clock, scheduled)
    launch = PiAdapter().launch(
        Plan(
            binary="pi",
            prompt="p",
            model=None,
            effort=None,
            session_id=None,
            workdir=tmp_path,
        )
    )
    from dataclasses import replace

    stream = launch.parse
    pending_id = None

    def callback(line):
        nonlocal pending_id
        reply = json.loads(line)
        if reply.get("command") == "get_state":
            current_id = reply.get("id")
            if pending_id is not None:
                stream.end_state(pending_id)
            stream.begin_state(current_id)
            pending_id = current_id
        return stream(line)

    launch = replace(launch, parse=callback)
    observed = []
    outcome = collect(
        run, launch, live=False, idle=1, hard=10, on_event=observed.append
    )
    return clock, run, observed, outcome


def test_get_state_responses_do_not_renew_idle(monkeypatch, tmp_path):
    scheduled = [(0.4 * (i + 1), _state_response(i)) for i in range(4)]

    clock, run, observed, outcome = _collect(monkeypatch, tmp_path, scheduled)

    assert outcome.timed_out is True
    assert run.lines.served >= 2
    assert observed == []
    assert clock.now <= 1.2


def test_ordinary_line_renews_idle(monkeypatch, tmp_path):
    ordinary = json.dumps(
        {
            "type": "auto_retry_start",
            "errorMessage": "transient",
            "attempt": 1,
            "delayMs": 100,
        }
    ).encode("utf-8")
    scheduled = [
        (0.8, ordinary),
        (1.2, _state_response(1)),
        (1.6, _state_response(2)),
        (2.0, _state_response(3)),
    ]

    clock, run, observed, outcome = _collect(monkeypatch, tmp_path, scheduled)

    assert outcome.timed_out is True
    assert len(observed) == 1
    assert observed[0].kind == "progress"
    assert 1.7 <= clock.now <= 1.9
