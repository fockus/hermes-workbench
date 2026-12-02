"""Resume by prefix replay and restart pick-up (workflow-engine Task 10, REQ-014, REQ-015): workflows/resume.py
behind ``WorkflowEngine.resume``. Real runner, real store under the temporary HERMES_HOME, a recording host."""

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from wf_contract_run import runner_pids, script
from wf_fakes import ScriptedHost

from workflows import bridge, resume
from workflows.engine import WorkflowEngine
from workflows.store import RunStore

HOLD = """import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("locked", flush=True)
sys.stdin.read()
"""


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


def _six(edit=None, count=6):
    lines = ["r.push(await agent('prompt %d%s', {label: 's%d'}))" % (n, "-edited" if n == edit else "", n)
             for n in range(1, count + 1)]
    return script("const r = []\n" + "\n".join(lines) + "\nreturn r", name="six")


def _run(engine, source):
    return engine.run(source, args={"k": 1}, budget_tokens=500, entry="user", approved=True)


def _crash(folder, keep=3):
    """The run folder as a crash after ``keep`` settled agents leaves it: that journal prefix, no result.json."""
    journal = folder / "journal.jsonl"
    lines = [line for line in journal.read_text(encoding="utf-8").splitlines() if json.loads(line)["index"] < keep]
    journal.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    (folder / "result.json").unlink()


def _value(summary):
    return json.loads(summary.result_path.read_text(encoding="utf-8"))["value"]


def _prompts(host):
    return [req["prompt"] for req in host.spawns]


def _crashed_run():
    summary = _run(WorkflowEngine(host=ScriptedHost(answers={"s%d" % n: {"ok": True, "text": "first-%d" % n}
                                                             for n in range(1, 7)})), _six())
    folder = RunStore().folder(summary.run_id)
    _crash(folder)
    return summary.run_id, folder


def test_run_killed_after_three_of_six_resumes_with_three_spawns():
    run_id, folder = _crashed_run()
    host = ScriptedHost()

    resumed = WorkflowEngine(host=host).resume(run_id)

    assert resumed.status == "done", resumed.text
    assert _prompts(host) == ["prompt 4", "prompt 5", "prompt 6"]
    assert _value(resumed)[:3] == ["first-1", "first-2", "first-3"]
    assert json.loads((folder / "result.json").read_text())["replayed"] == 3


def test_edited_fourth_prompt_replays_one_to_three_and_runs_four_to_six():
    summary = _run(WorkflowEngine(host=ScriptedHost()), _six())
    host = ScriptedHost()

    resumed = WorkflowEngine(host=host).resume(summary.run_id, script=_six(edit=4))

    folder = RunStore().folder(summary.run_id)
    assert resumed.status == "done", resumed.text
    assert _prompts(host) == ["prompt 4-edited", "prompt 5", "prompt 6"]
    assert "prompt 4-edited" in (folder / "script.js").read_text(encoding="utf-8")
    assert (folder / "script.js").stat().st_mode & 0o777 == 0o600


def test_request_carries_the_stored_args_budget_and_the_run_folder():
    run_id, folder = _crashed_run()

    req = resume.request(folder)

    assert req == {"script": (folder / "script.js").read_text(encoding="utf-8"), "args": {"k": 1},
                   "runDir": str(folder), "budget": 500, "replay": str(folder / "journal.jsonl")}
    assert not (folder / "result.json").exists()


def test_request_without_a_journal_has_no_replay():
    run_id, folder = _crashed_run()
    (folder / "journal.jsonl").write_text("", encoding="utf-8")

    assert "replay" not in resume.request(folder)


def test_restart_picks_up_an_unfinished_run():
    run_id, folder = _crashed_run()
    done = _run(WorkflowEngine(host=ScriptedHost()), _six(count=1))
    host = ScriptedHost()

    pending = resume.unfinished()
    summaries = resume.resume_all(WorkflowEngine(host=host))

    assert pending == [run_id] and done.run_id not in pending
    assert [(s.run_id, s.status) for s in summaries] == [(run_id, "done")]
    assert (folder / "result.json").is_file() and _prompts(host) == ["prompt 4", "prompt 5", "prompt 6"]
    assert resume.unfinished() == []


def test_unfinished_lists_runs_oldest_first():
    store = RunStore()
    for run_id in ("wf-20261102-000000-bbbbbb", "wf-20261101-000000-aaaaaa"):
        store.create(run_id, "return 1", {})

    assert resume.unfinished(store) == ["wf-20261101-000000-aaaaaa", "wf-20261102-000000-bbbbbb"]


def test_one_failing_run_does_not_stop_the_rest():
    store = RunStore()
    for run_id in ("wf-20261101-000000-aaaaaa", "wf-20261102-000000-bbbbbb"):
        store.create(run_id, "return 1", {})

    class Engine:
        def resume(self, run_id):
            if run_id.endswith("aaaaaa"):
                raise RuntimeError("boom")
            return run_id

    assert resume.resume_all(Engine(), store) == ["wf-20261102-000000-bbbbbb"]


def test_a_run_held_by_a_live_driver_is_not_resumed():
    run_id, folder = _crashed_run()
    holder = subprocess.Popen([sys.executable, "-c", HOLD, str(folder / bridge.LOCK_NAME)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    host = ScriptedHost()
    try:
        assert holder.stdout.readline().strip() == "locked"

        pending, req = resume.unfinished(), resume.request(folder)
        resumed = WorkflowEngine(host=host).resume(run_id)
    finally:
        holder.stdin.close()
        holder.wait(10)

    assert pending == [] and req == "run %s is still running" % run_id
    assert resumed.status == "failed" and host.spawns == []
    assert not (folder / "result.json").exists()


def test_two_concurrent_resumes_drive_the_run_once():
    run_id, folder = _crashed_run()
    entered, go = threading.Event(), threading.Event()

    def hold(req):
        if req["label"] == "s4":
            entered.set()
            go.wait(20)

    host = ScriptedHost(on_spawn=hold)
    box = {}
    first = threading.Thread(target=lambda: box.update(a=WorkflowEngine(host=host).resume(run_id)))
    first.start()
    assert entered.wait(20)

    second = WorkflowEngine(host=host).resume(run_id)
    go.set()
    first.join(30)

    assert second.status == "failed" and "already running" in second.text
    assert box["a"].status == "done", box["a"].text
    assert _prompts(host) == ["prompt 4", "prompt 5", "prompt 6"]
    assert json.loads((folder / "result.json").read_text())["status"] == "done"


def test_a_stopped_run_resumes_its_unfinished_agent():
    started, release = threading.Event(), threading.Event()

    def block(req):
        if req["label"] == "s2":
            started.set()
            release.wait(20)

    box = {}
    worker = threading.Thread(target=lambda: box.update(s=_run(WorkflowEngine(host=ScriptedHost(on_spawn=block)),
                                                               _six(count=3))))
    worker.start()
    assert started.wait(20)
    run_id = bridge.live()[0]
    assert bridge.control(run_id, {"op": "abort"})
    worker.join(30)
    release.set()
    host = ScriptedHost()

    resumed = WorkflowEngine(host=host).resume(run_id)

    assert box["s"].status == "stopped", box["s"].text
    assert resumed.status == "done", resumed.text
    assert _prompts(host) == ["prompt 2", "prompt 3"]


def test_a_run_without_script_is_refused_and_not_unfinished():
    store = RunStore()
    folder = store.create("wf-20261101-000000-aaaaaa", "return 1", {})
    (folder / "script.js").unlink()

    assert resume.request(folder) == "run wf-20261101-000000-aaaaaa has no script"
    assert resume.unfinished(store) == []


def test_a_symlinked_or_misnamed_folder_is_skipped_and_refused(tmp_path):
    store = RunStore()
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "script.js").write_text("return 1", encoding="utf-8")
    store.root.mkdir(parents=True, exist_ok=True)
    link = store.root / "wf-20261101-000000-aaaaaa"
    link.symlink_to(real)
    odd = store.root / "notarun"
    odd.mkdir()
    (odd / "script.js").write_text("return 1", encoding="utf-8")

    assert resume.unfinished(store) == []
    assert isinstance(resume.request(link), str) and isinstance(resume.request(odd), str)
    assert (real / "script.js").read_text(encoding="utf-8") == "return 1"


def test_an_unreadable_script_is_refused_and_keeps_the_previous_result():
    folder = RunStore().create("wf-20261101-000000-aaaaaa", "return 1", {})
    (folder / "script.js").write_bytes(b"return '\xff'")
    (folder / "result.json").write_text('{"status": "done"}', encoding="utf-8")

    assert resume.request(folder) == "run wf-20261101-000000-aaaaaa has no readable script"
    assert (folder / "result.json").read_text(encoding="utf-8") == '{"status": "done"}'
