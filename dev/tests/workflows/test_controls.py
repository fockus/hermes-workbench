"""Kanban tasks per agent and the run controls (workflow-engine REQ-024, REQ-025, REQ-033): real runner, fake
host, the autouse temporary HERMES_HOME (tests/workflows/conftest.py)."""

import contextlib
import io
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from wf_contract_run import in_thread, runner_pids, script, wait_for
from wf_fakes import ScriptedHost

from workflows import bridge, uc_socket
from workflows.board import Board
from workflows.controls import Controls, cli
from workflows.diagram import mermaid
from workflows.engine import WorkflowEngine, finish
from workflows.store import RunStore, new_run_id

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parents[1]


@pytest.fixture(autouse=True)
def no_runner_left():
    yield
    deadline = time.monotonic() + 5
    while runner_pids() and time.monotonic() < deadline:
        time.sleep(0.05)
    left = runner_pids()
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, "runner processes outlived their run: %s" % left


class HeldHost(ScriptedHost):
    """A spawn whose label is in ``hold`` waits until it is aborted, then answers skipped."""

    def __init__(self, hold=(), **kw):
        super().__init__(**kw)
        self.hold, self.events, self.started = set(hold), {}, threading.Event()

    def spawn(self, req):
        if req.get("label") not in self.hold:
            return super().spawn(req)
        with self.lock:
            self.spawns.append(dict(req))
            event = self.events.setdefault(req["agentId"], threading.Event())
        self.started.set()
        event.wait(15)
        return {"ok": False, "error": "stopped", "skipped": True}

    def abort(self, agent_id):
        super().abort(agent_id)
        with self.lock:
            self.events.setdefault(agent_id, threading.Event()).set()


def _wired(host):
    box = {}
    engine = WorkflowEngine(host=host, on_progress=lambda rid, entries: box["c"].feed(rid, entries))
    box["c"] = Controls(engine, host=host)
    return engine, box["c"]


def _start(engine, source):
    thread, box = in_thread(engine.run, source, approved=True)
    run_id = wait_for(lambda: (bridge.live() or [None])[0], 15)
    assert run_id, "the run never went live"
    return thread, box, run_id


def _record(run_id):
    return json.loads((RunStore().folder(run_id) / "result.json").read_text(encoding="utf-8"))


def test_kanban_tasks_per_agent_on_a_temporary_board():
    kb = pytest.importorskip("hermes_cli.kanban_db")
    host = ScriptedHost(answers={"k-bad": {"ok": False, "error": "boom"}})
    board = Board()
    summary = WorkflowEngine(host=host, on_progress=board.feed).run(script(
        "await agent('one', {label: 'k-one'})\nawait agent('two', {label: 'k-two'})\n"
        "return await agent('bad', {label: 'k-bad'})"), approved=True)
    path = kb.kanban_db_path(board="workflows")
    with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % path, uri=True)) as conn:
        rows = {title.split(" · ")[0]: (title, status, kind)
                for title, status, kind in conn.execute("SELECT title, status, block_kind FROM tasks")}
    assert sorted(rows) == ["k-bad", "k-one", "k-two"]
    assert all(title.endswith(" · " + summary.run_id) for title, _, _ in rows.values())
    assert rows["k-one"][1] == rows["k-two"][1] == "done"
    assert rows["k-bad"][1:] == ("blocked", "capability")
    assert not any(status in ("ready", "todo", "running", "triage") for _, status, _ in rows.values())


def test_skip_yields_null():
    host = HeldHost(hold={"slow"})
    engine, controls = _wired(host)
    thread, box, run_id = _start(engine, script(
        "const r = await parallel([() => agent('f', {label: 'fast'}), () => agent('s', {label: 'slow'})])\n"
        "return {fast: r[0], slow: r[1]}"))
    assert host.started.wait(10)
    assert "skipping" in controls.command("skip %s slow" % run_id)
    thread.join(10)
    assert not thread.is_alive()
    value = _record(run_id)["value"]
    assert value["slow"] is None and value["fast"].startswith("answer-")


def test_stop_ends_the_run():
    host = HeldHost(hold={"held"})
    engine, controls = _wired(host)
    thread, box, run_id = _start(engine, script("return await agent('h', {label: 'held'})"))
    assert host.started.wait(10)
    assert "stopping" in controls.stop(run_id)
    thread.join(10)
    assert not thread.is_alive() and box["value"].status == "stopped"
    assert "stopped" in controls.show(run_id)
    assert controls.stop(run_id) == "run %s is not running in this process" % run_id


def test_resume_reruns_a_stopped_runs_unfinished_agent():
    pytest.importorskip("workflows.resume", reason="workflows.resume (WE-RES, Task 10) is not built")
    host = HeldHost(hold={"held"})
    engine, controls = _wired(host)
    thread, box, run_id = _start(engine, script("await agent('a', {label: 'first'})\n"
                                                "return await agent('h', {label: 'held'})"))
    assert host.started.wait(10)
    controls.stop(run_id)
    thread.join(10)
    host.hold.clear()
    assert controls.resume(run_id) == "resuming %s" % run_id
    assert wait_for(lambda: (RunStore().folder(run_id) / "result.json").is_file()
                    and _record(run_id)["status"] == "done", 15)
    assert [s["label"] for s in host.spawns].count("held") == 2
    assert [s["label"] for s in host.spawns].count("first") == 1


def test_list_and_show_name_a_live_and_a_stored_run():
    store, stored = RunStore(), new_run_id()
    folder = store.create(stored, "return 1", {})
    entries = [{"type": "workflow_phase", "index": 0, "title": "Plan"},
               {"type": "workflow_agent", "index": 0, "label": "plan-a", "state": "done", "phaseTitle": "Plan"}]
    diagram = mermaid(entries)
    finish(store, folder, stored, {"status": "completed", "value": 1, "errors": {"x": "boom"}},
           extra={"diagram": diagram})
    (folder / "worktrees.jsonl").write_text(json.dumps({"label": "ed", "branch": "wf/%s/ed" % stored,
                                                        "changed": True}) + "\n")
    host = HeldHost(hold={"held"})
    engine, controls = _wired(host)
    thread, box, live = _start(engine, script("return await agent('h', {label: 'held'})"))
    try:
        listed = controls.command("list").splitlines()
        assert "%s running" % live in listed and "%s done" % stored in listed
        assert "running" in controls.command("show %s" % live)
        shown = controls.command("show %s" % stored)
        assert "workflow %s done" % stored in shown and "x: boom" in shown
        assert "```mermaid" in shown and all(line.strip() in shown for line in diagram.splitlines())
        assert "wf/%s/ed" % stored in shown
        assert controls.command("frobnicate").startswith("usage: /workflow")
    finally:
        controls.stop(live)
        thread.join(10)


def test_cli_runs_with_no_tty(tmp_path, wf_home):
    source = tmp_path / "flow.js"
    source.write_text(script("return await agent('cli step', {label: 'c'})"))
    code = ("import os, sys\nos.environ['HERMES_HOME'] = sys.argv[1]\nsys.path[:0] = [sys.argv[2], sys.argv[3]]\n"
            "from wf_fakes import ScriptedHost\nfrom workflows.controls import Controls, cli\n"
            "from workflows.engine import WorkflowEngine\n"
            "sys.exit(cli(['run', sys.argv[4]], controls=Controls(WorkflowEngine(host=ScriptedHost()))))\n")
    env = {k: v for k, v in os.environ.items() if k not in ("HOME", "HERMES_HOME")}
    done = subprocess.run([sys.executable, "-c", code, str(wf_home), str(REPO), str(TESTS), str(source)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, env=env, cwd=tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "workflow wf-" in done.stdout and " done" in done.stdout
    out = io.StringIO()
    assert cli(["show", "../../etc"], out=out, controls=Controls(WorkflowEngine(host=ScriptedHost()))) == 1
    assert "not a run id" in out.getvalue()


def test_socket_handle_runs_lists_and_stops(monkeypatch):
    home = Path(tempfile.mkdtemp(prefix="wfs-", dir="/tmp"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    host = HeldHost(hold={"held"})
    engine, controls = _wired(host)
    server = uc_socket.serve(uc_socket.default_path(), controls.handle)
    try:
        path = uc_socket.default_path()
        ran = uc_socket.ask(path, {"op": "run", "script": script("return await agent('u', {label: 'uc'})")})
        assert ran["ok"] and ran["status"] == "done" and ran["run_id"].startswith("wf-")
        assert ran["run_id"] in uc_socket.ask(path, {"op": "list"})["text"]
        assert "done" in uc_socket.ask(path, {"op": "show", "run_id": ran["run_id"]})["text"]
        thread, box = in_thread(uc_socket.ask, path, {"op": "run", "script": script(
            "return await agent('h', {label: 'held'})")})
        assert host.started.wait(10)
        live = bridge.live()[0]
        assert uc_socket.ask(path, {"op": "stop", "run_id": live})["ok"]
        thread.join(10)
        assert box["value"]["status"] == "stopped"
        assert uc_socket.ask(path, {"op": "frob"})["ok"] is False
    finally:
        server.close()
        shutil.rmtree(home, ignore_errors=True)
    assert not path.exists()


def test_steer_without_host_support_says_so():
    controls = Controls(WorkflowEngine(host=ScriptedHost()), host=ScriptedHost())
    controls.feed("wf-1", [{"type": "workflow_agent", "index": 0, "label": "w", "state": "start", "agentId": "wf-agent-0"}])
    assert "not built yet" in controls.steer("wf-1", "w", "go left")

    class Steerable(ScriptedHost):
        steered = []

        def steer(self, agent_id, text):
            self.steered.append((agent_id, text))

    host = Steerable()
    controls = Controls(WorkflowEngine(host=host), host=host)
    controls.feed("wf-1", [{"type": "workflow_agent", "index": 0, "label": "w", "state": "start", "agentId": "wf-agent-0"}])
    assert "steered" in controls.steer("wf-1", "w", "go left")
    assert host.steered == [("wf-1/wf-agent-0", "go left")]


def test_socket_stop_of_a_run_not_live_here_never_asks_the_socket_again(monkeypatch):
    home = Path(tempfile.mkdtemp(prefix="wfs-", dir="/tmp"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    asked = []
    store, run_id = RunStore(), new_run_id()
    store.create(run_id, "return 1", {})
    controls = Controls(WorkflowEngine(host=ScriptedHost()), ask=lambda *a, **k: asked.append(a) or {"ok": True})

    reply = controls.handle({"op": "stop", "run_id": run_id})

    assert reply == {"ok": False, "text": "run %s is not running in this process" % run_id}
    assert asked == []
    controls.stop(run_id)
    shutil.rmtree(home, ignore_errors=True)
    assert len(asked) == 1 and asked[0][1] == {"op": "stop", "run_id": run_id}
