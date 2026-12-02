"""The run seams WE-RES and WE-UI call: progress, the live registry and its controls, the run lock, resume
through workflows.resume, and ``finish`` (workflow-engine stage 2 of WE-ERR). Real runner, fake host."""

import fcntl
import importlib
import json
import os
import signal
import sys
import threading
import time
import types

import pytest
from wf_contract_run import runner_pids, script
from wf_fakes import ScriptedHost

from workflows import bridge
from workflows.engine import WorkflowEngine, finish
from workflows.store import RunStore

TWO = "const a = await agent('one', {label: 'one'})\nreturn {a, b: await agent('two', {label: 'two'})}"


@pytest.fixture(autouse=True)
def no_runner_left():
    yield
    deadline = time.monotonic() + 3
    while runner_pids() and time.monotonic() < deadline:
        time.sleep(0.05)
    left = runner_pids()
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, "runner processes outlived their run: %s" % left


def _run(engine, source):
    return engine.run(source, args=None, budget_tokens=None, entry="user", approved=True)


def _in_thread(fn):
    box: dict = {}
    thread = threading.Thread(target=lambda: box.update(value=fn()), daemon=True)
    thread.start()
    return thread, box


class BlockingHost(ScriptedHost):
    """``spawn`` blocks until ``abort`` of its agent (then answers skipped) or ``release``."""

    def __init__(self):
        super().__init__()
        self.entered, self.release, self.aborted = threading.Event(), threading.Event(), set()
        self.first: dict = {}

    def spawn(self, req):
        self.first = self.first or dict(req)
        self.entered.set()
        self.release.wait(20)
        if req["agentId"] in self.aborted:
            return {"ok": False, "skipped": True, "error": "stopped"}
        return {"ok": True, "text": "late"}

    def abort(self, agent_id):
        self.aborted.add(agent_id)
        self.release.set()


def test_on_progress_receives_agent_entries_in_order():
    seen: list = []
    engine = WorkflowEngine(host=ScriptedHost(), on_progress=lambda run_id, entries: seen.append((run_id, entries)))

    summary = _run(engine, script(TWO))

    assert summary.status == "done" and seen and {run_id for run_id, _ in seen} == {summary.run_id}
    rows = [(e["index"], e["state"]) for _, batch in seen for e in batch if e.get("type") == "workflow_agent"]
    assert rows.index((0, "start")) < rows.index((0, "done")) < rows.index((1, "start")) < rows.index((1, "done"))


def test_on_progress_that_raises_does_not_fail_the_run():
    def boom(run_id, entries):
        raise RuntimeError("card broke")

    summary = _run(WorkflowEngine(host=ScriptedHost(), on_progress=boom), script(TWO))

    assert summary.status == "done", summary.text


def test_control_abort_of_a_live_run_reports_stopped():
    host = BlockingHost()
    thread, box = _in_thread(lambda: _run(WorkflowEngine(host=host), script(TWO)))
    assert host.entered.wait(20)
    run_id = host.first["runId"]

    during = bridge.live()
    sent = bridge.control(run_id, {"op": "abort"})
    thread.join(30)

    assert run_id in during and sent is True
    assert box["value"].status == "stopped", box["value"].text
    assert run_id not in bridge.live()


def test_control_skip_by_agent_gives_null():
    host = BlockingHost()
    thread, box = _in_thread(lambda: _run(WorkflowEngine(host=host), script(
        "return {skipped: await agent('one', {label: 'one'})}")))
    assert host.entered.wait(20)
    run_id, agent = host.first["agentId"].split("/")

    assert bridge.control(run_id, {"op": "skip", "agent": agent}) is True
    thread.join(30)

    summary = box["value"]
    assert summary.status == "done", summary.text
    assert json.loads(summary.result_path.read_text())["value"] == {"skipped": None}
    assert bridge.control("wf-not-live", {"op": "abort"}) is False


def test_run_lock_is_held_while_driving_and_free_after():
    seen: dict = {}

    def on_spawn(req):
        folder = RunStore().folder(req["runId"])
        seen["held"] = bridge.held(folder)
        seen["second"] = bridge.drive(ScriptedHost(), {"script": script("return 1"), "runDir": str(folder)})

    summary = _run(WorkflowEngine(host=ScriptedHost(on_spawn=on_spawn)), script("return await agent('one')"))

    folder = summary.result_path.parent
    assert summary.status == "done" and seen["held"] is True
    assert seen["second"]["status"] == "failed" and "already running" in seen["second"]["error"]
    assert bridge.held(folder) is False
    assert oct((folder / "run.lock").stat().st_mode & 0o777) == "0o600"


def _resume_module(monkeypatch, answer=None):
    calls: list = []

    def request(folder, script_source):
        calls.append((folder, script_source))
        if answer is not None:
            return answer
        return {"script": (folder / "script.js").read_text(), "args": None, "runDir": str(folder),
                "budget": None, "replay": str(folder / "journal.jsonl")}

    monkeypatch.setitem(sys.modules, "workflows.resume", types.SimpleNamespace(request=request))
    return calls


def _mark(summary, status):
    record = json.loads(summary.result_path.read_text())
    summary.result_path.write_text(json.dumps({**record, "status": status}))


def test_resume_without_the_resume_module_keeps_the_refusal(monkeypatch):
    monkeypatch.setitem(sys.modules, "workflows.resume", None)
    engine = WorkflowEngine(host=ScriptedHost())
    unfinished, stopped = _run(engine, script("return 1")), _run(engine, script("return 2"))
    unfinished.result_path.unlink()
    _mark(stopped, "stopped")

    refused, kept = engine.resume(unfinished.run_id), engine.resume(stopped.run_id)

    assert refused.status == "failed" and "Task 10" in refused.text
    assert kept.status == "stopped"


def test_resume_drives_the_request_of_the_resume_module(monkeypatch):
    host = ScriptedHost()
    engine = WorkflowEngine(host=host)
    stopped, done = _run(engine, script(TWO)), _run(engine, script("return 3"))
    _mark(stopped, "stopped")
    calls = _resume_module(monkeypatch)

    resumed, again = engine.resume(stopped.run_id), engine.resume(done.run_id)

    record = json.loads(resumed.result_path.read_text())
    assert resumed.status == "done" and record["status"] == "done" and record["replayed"] == 2
    assert len(host.spawns) == 2  # the journal answered both agents
    assert [c[0].name for c in calls] == [stopped.run_id] and again.text == done.text


def test_resume_with_a_refusal_of_the_resume_module_fails_with_its_reason(monkeypatch):
    engine = WorkflowEngine(host=ScriptedHost())
    summary = _run(engine, script("return 1"))
    calls = _resume_module(monkeypatch, answer="the script changed before the first agent")

    refused = engine.resume(summary.run_id, script="return 2")

    assert calls == [(summary.result_path.parent, "return 2")]
    assert (refused.run_id, refused.status) == (summary.run_id, "failed")
    assert refused.text == "workflow failed: the script changed before the first agent"


def test_finish_merges_extra_without_overriding_status():
    store = RunStore()
    folder = store.create("wf-seam-1", "return 1", {})
    done = {"status": "completed", "value": 1, "errors": {"a": "broke"}, "agentCount": 1}

    summary = finish(store, folder, "wf-seam-1", done,
                     extra={"status": "bogus", "run_id": "x", "errors": {}, "resumed_from": "wf-old"})

    record = json.loads(summary.result_path.read_text())
    assert (record["run_id"], record["status"], list(record["errors"])) == ("wf-seam-1", "done", ["a"])
    assert record["resumed_from"] == "wf-old" and summary.status == "done"


def test_resume_of_a_held_run_is_refused_without_writing_the_run_folder(monkeypatch):
    engine = WorkflowEngine(host=ScriptedHost())
    summary = _run(engine, script("return 1"))
    _mark(summary, "stopped")
    before = summary.result_path.read_bytes()
    calls = _resume_module(monkeypatch)
    fd = os.open(summary.result_path.parent / "run.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        refused = engine.resume(summary.run_id)
    finally:
        os.close(fd)

    assert refused.status == "failed" and "already running" in refused.text
    assert summary.result_path.read_bytes() == before and calls == []


def test_a_session_is_live_only_after_its_run_line(monkeypatch):
    seen, write = [], bridge._Session.write

    def spy(self, line):
        if line.startswith('{"op": "run"'):
            seen.append(self.scope in bridge.live())
        write(self, line)

    monkeypatch.setattr(bridge._Session, "write", spy)
    _run(WorkflowEngine(host=ScriptedHost()), script("return 1"))

    assert seen == [False]


def test_a_broken_resume_module_is_not_mistaken_for_a_missing_one(monkeypatch):
    engine = WorkflowEngine(host=ScriptedHost())
    summary = _run(engine, script("return 1"))
    _mark(summary, "stopped")
    real = importlib.import_module
    failures = [ImportError("cannot import name 'x' from 'workflows.limits'"), ModuleNotFoundError(name="numpyx")]

    def broken(name, *args):
        if name == "workflows.resume":
            raise failures.pop(0)
        return real(name, *args)

    monkeypatch.setattr(importlib, "import_module", broken)

    with pytest.raises(ImportError, match="cannot import name"):
        engine.resume(summary.run_id)
    with pytest.raises(ModuleNotFoundError):
        engine.resume(summary.run_id)
