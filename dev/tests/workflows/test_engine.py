"""workflows.engine with a scripted host: the summary, one runner per run, the run store and resume
(spec workflow-engine Task 4: REQ-013, REQ-032, REQ-035, REQ-036)."""

import _thread
import contextvars
import json
import os
import signal
import stat
import sys
import threading
import time

import pytest
from wf_contract_run import runner_pids, script
from wf_fakes import ScriptedHost

from workflows import bridge
from workflows.engine import WorkflowEngine
from workflows.store import RunStore, runs_root

SECRET = "sk-ant-api03-" + "A" * 40
DAY = 86400


@pytest.fixture(autouse=True)
def no_runner_left():
    """Every runner/main.mjs this test started is gone when it ends."""
    yield
    deadline = time.monotonic() + 3
    while runner_pids() and time.monotonic() < deadline:
        time.sleep(0.05)
    left = runner_pids()
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, "runner processes outlived their run: %s" % left


def _run(engine, source, **kw):
    return engine.run(source, args=kw.get("args"), budget_tokens=None, entry="user", approved=True)


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_run_summary_is_bounded_carries_id_and_paths_and_masks_secrets():
    pytest.importorskip("agent.redact")
    engine = WorkflowEngine(host=ScriptedHost())
    big = _run(engine, script("const a = await agent('one', {label: 'one'})\n"
                              "return {blob: 'x'.repeat(60000), key: 'sk-ant-api03-' + 'A'.repeat(40), a}"))
    short = _run(engine, script("return {key: 'sk-ant-api03-' + 'A'.repeat(40), n: 1}"))

    for summary in (big, short):
        assert summary.status == "done", summary.text
        assert len(summary.text) <= 5000
        for needle in (summary.run_id, str(summary.result_path), str(summary.journal_path)):
            assert needle in summary.text
        assert SECRET not in summary.text
    assert json.loads(big.result_path.read_text())["value"]["a"] == "answer-1"
    assert '"n": 1' in short.text


def test_two_concurrent_runs_use_two_runners_and_a_killed_one_spares_the_other():
    seen, a_in, release = {}, threading.Event(), threading.Event()

    def on_spawn(req):
        if req["label"] == "a1":
            seen["a"] = set(runner_pids())
            a_in.set()
            release.wait(10)
        elif req["label"] == "b1":
            seen["both"] = set(runner_pids())
            for pid in seen["a"]:
                os.kill(pid, signal.SIGKILL)
            release.set()

    engine, box = WorkflowEngine(host=ScriptedHost(on_spawn=on_spawn)), {}
    first = threading.Thread(target=lambda: box.update(a=_run(engine, script(
        "await agent('x', {label: 'a1'})\nreturn await agent('y', {label: 'a2'})"))))
    first.start()
    assert a_in.wait(15)
    box["b"] = _run(engine, script("await agent('x', {label: 'b1'})\nreturn await agent('y', {label: 'b2'})"))
    first.join(30)

    assert len(seen["a"]) == 1 and len(seen["both"]) == 2
    assert box["b"].status == "done"
    assert box["a"].status == "failed" and "without a done line" in box["a"].text


def test_run_folder_is_private_and_runs_older_than_14_days_are_removed(wf_home):
    engine = WorkflowEngine(host=ScriptedHost())
    old, recent = (_run(engine, script("return %d" % n)) for n in (1, 2))
    for summary, days in ((old, 15), (recent, 13)):
        stamp = time.time() - days * DAY
        folder = summary.result_path.parent
        for path in [*folder.iterdir(), folder]:
            os.utime(path, (stamp, stamp))

    source = script("return await agent('stored')")
    summary = _run(engine, source)
    folder, runs = summary.result_path.parent, wf_home / "workflows" / "runs"

    assert folder.parent == runs
    assert (folder / "script.js").read_text() == source and summary.journal_path.is_file()
    assert {_mode(p) for p in (runs.parent, runs, folder)} == {0o700}
    assert {_mode(p) for p in folder.iterdir()} == {0o600}
    assert not old.result_path.parent.exists() and recent.result_path.parent.exists()


def test_resume_returns_the_stored_summary_of_a_finished_run():
    engine = WorkflowEngine(host=ScriptedHost())
    summary = _run(engine, script("return await agent('one')"))

    again = WorkflowEngine(host=ScriptedHost()).resume(summary.run_id)

    assert (again.run_id, again.status, again.text) == (summary.run_id, "done", summary.text)


def test_resume_of_an_unfinished_or_unknown_run_fails_with_a_reason(monkeypatch):
    monkeypatch.setitem(sys.modules, "workflows.resume", None)
    summary = _run(WorkflowEngine(host=ScriptedHost()), script("return 1"))
    summary.result_path.unlink()
    engine = WorkflowEngine(host=ScriptedHost())

    unfinished = engine.resume(summary.run_id)
    unknown, bad = engine.resume("wf-nope"), engine.resume("../../etc")

    assert unfinished.status == "failed" and "Task 10" in unfinished.text
    assert unknown.status == bad.status == "failed" and "no run" in unknown.text and "not a run id" in bad.text


def test_run_without_a_host_and_without_agents_module_fails_naming_it(monkeypatch):
    monkeypatch.setitem(sys.modules, "workflows.agents", None)

    summary = WorkflowEngine().run(script("return 1"), args=None, budget_tokens=None, entry="user")

    assert summary.status == "failed" and "workflows/agents.py" in summary.text


def test_a_name_runs_the_source_the_host_loads():
    host = ScriptedHost(scripts={"double": script("return args.n * 2", name="double")})

    summary = _run(WorkflowEngine(host=host), "double", args={"n": 21})
    missing = _run(WorkflowEngine(host=host), "absent")

    assert summary.status == "done" and json.loads(summary.result_path.read_text())["value"] == 42
    assert missing.status == "failed" and "no workflow absent" in missing.text


def test_a_refused_script_fails_with_its_line_before_any_agent():
    host = ScriptedHost()

    summary = _run(WorkflowEngine(host=host), script("await agent('a')\nconst t = Date.now()"))

    assert summary.status == "failed" and "line 3" in summary.text and not host.spawns


def test_summary_masks_a_multiline_config_password_and_a_nested_password_field():
    pytest.importorskip("agent.redact")
    summary = _run(WorkflowEngine(host=ScriptedHost()), script(
        "return {cfg: 'user: bob\\npassword: hunter2-plain-secret\\nport: 5432',"
        " db: {password: {value: 'nested-s3cr3t-value'}}}"))

    assert summary.status == "done", summary.text
    assert "hunter2-plain-secret" not in summary.text and "nested-s3cr3t-value" not in summary.text


def test_summary_withholds_a_password_when_the_redactor_has_no_field_name_check(monkeypatch):
    redact = pytest.importorskip("agent.redact")
    monkeypatch.delattr(redact, "is_secret_field_name", raising=False)
    summary = _run(WorkflowEngine(host=ScriptedHost()), script(
        "return {cfg: 'user: bob\\npassword: hunter2-plain-secret\\nport: 5432',"
        " db: {password: {value: 'nested-s3cr3t-value'}}}"))

    assert summary.status == "done", summary.text
    assert "hunter2-plain-secret" not in summary.text and "nested-s3cr3t-value" not in summary.text


def _hold_a1_until_aborted(host):
    a_in, aborted = threading.Event(), threading.Event()
    real_abort = host.abort

    def abort(agent_id):
        real_abort(agent_id)
        aborted.set()

    def on_spawn(req):
        if req["label"] == "a1":
            a_in.set()
            aborted.wait(10)

    host.abort, host.on_spawn = abort, on_spawn
    return a_in


def test_a_shared_host_aborts_only_the_crashed_runs_agent_under_a_run_scoped_id():
    host = ScriptedHost()
    a_in = _hold_a1_until_aborted(host)
    engine, box = WorkflowEngine(host=host), {}
    first = threading.Thread(target=lambda: box.update(a=_run(engine, script(
        "return await agent('x', {label: 'a1'})"))))
    first.start()
    assert a_in.wait(15)
    a_pids = set(runner_pids())
    b_thread = threading.Thread(target=lambda: box.update(b=_run(engine, script(
        "return await agent('x', {label: 'b1'})"))))
    for pid in a_pids:
        os.kill(pid, signal.SIGKILL)
    b_thread.start()
    first.join(30)
    b_thread.join(30)

    a_id = next(s["agentId"] for s in host.spawns if s["label"] == "a1")
    b_id = next(s["agentId"] for s in host.spawns if s["label"] == "b1")
    assert box["a"].status == "failed" and box["b"].status == "done"
    assert a_id.startswith(box["a"].run_id + "/") and b_id.startswith(box["b"].run_id + "/")
    assert host.aborts == [a_id]


def test_an_interrupt_in_the_bridge_aborts_the_agent_in_flight(tmp_path):
    release = threading.Event()
    host = ScriptedHost(on_spawn=lambda req: (_thread.interrupt_main(), release.wait(10)))
    real_abort = host.abort
    host.abort = lambda agent_id: (real_abort(agent_id), release.set())
    run_dir = tmp_path / "wf-test-1"
    run_dir.mkdir()

    with pytest.raises(KeyboardInterrupt):
        bridge.drive(host, {"script": script("return await agent('x')"), "args": None,
                            "runDir": str(run_dir), "budget": None})

    assert len(host.aborts) == 1 and host.aborts[0].startswith("wf-test-1/")


CALLER = contextvars.ContextVar("caller", default=None)


def test_host_calls_see_the_callers_context_variables():
    seen = []
    token = CALLER.set("profile-x")
    try:
        _run(WorkflowEngine(host=ScriptedHost(on_spawn=lambda req: seen.append(CALLER.get()))),
             script("return await agent('x')"))
    finally:
        CALLER.reset(token)

    assert seen == ["profile-x"]


def test_runs_root_follows_the_context_local_hermes_home_override(tmp_path):
    constants = pytest.importorskip("hermes_constants")
    token = constants.set_hermes_home_override(tmp_path / "profile")
    try:
        root = runs_root()
    finally:
        constants.reset_hermes_home_override(token)

    assert root == tmp_path / "profile" / "workflows" / "runs"


def test_prune_keeps_old_folders_that_are_not_runs(tmp_path):
    store, stamp = RunStore(tmp_path / "runs"), time.time() - 30 * DAY
    archive, lookalike = store.root / "archive", store.root / "wf-archive"
    for folder in (archive, lookalike):
        folder.mkdir(parents=True)
        os.utime(folder, (stamp, stamp))

    store.prune()

    assert archive.is_dir() and lookalike.is_dir()


def test_resume_of_a_long_non_run_id_does_not_echo_it():
    bad = "sk-ant-api03-" + "B" * 5200

    summary = WorkflowEngine(host=ScriptedHost()).resume(bad)

    assert summary.status == "failed" and len(summary.text) < 200 and "BBBB" not in summary.text


def test_a_done_line_carrying_nan_fails_the_run(tmp_path):
    fake = tmp_path / "nan-runner.mjs"
    fake.write_text("process.stdin.once('data', () => process.stdout.write("
                    "'{\"op\": \"done\", \"status\": \"completed\", \"value\": NaN}\\n'))\n")

    done = bridge.drive(ScriptedHost(), {"script": "", "runDir": str(tmp_path)}, runner=fake)

    assert done["status"] == "failed" and "not a JSON object" in done["error"]
