"""Run controls across processes and threads (workflow-engine REQ-025, REQ-033): a separate-process resume
waits for its run, a run another process holds reads running, a refused socket run is not ok, skip names only
a running agent, and the profile context reaches the resume thread."""

import contextvars
import io
import threading

from test_controls import HeldHost
from wf_contract_run import in_thread, script, wait_for
from wf_fakes import ScriptedHost

from workflows import bridge
from workflows.controls import Controls, Refused, cli
from workflows.engine import RunSummary, WorkflowEngine
from workflows.store import RunStore, new_run_id

PROFILE = contextvars.ContextVar("PROFILE", default="default")


class ResumeEngine:
    """Only ``resume``: slow, so a caller that does not wait for it is caught."""

    def __init__(self, status="done"):
        self.status, self.calls, self.done = status, [], threading.Event()

    def resume(self, run_id):
        threading.Event().wait(0.5)
        self.calls.append((run_id, PROFILE.get()))
        self.done.set()
        return RunSummary(run_id, self.status, "workflow %s %s" % (run_id, self.status), None, None)


def _stored_run():
    run_id = new_run_id()
    return run_id, RunStore().create(run_id, "return 1", {})


def test_cli_resume_waits_for_the_run_and_exits_by_its_status():
    run_id, _ = _stored_run()
    for status, code in (("done", 0), ("failed", 1)):
        engine, out = ResumeEngine(status), io.StringIO()

        assert cli(["resume", run_id], out=out, controls=Controls(engine)) == code

        assert engine.calls == [(run_id, "default")]
        assert "workflow %s %s" % (run_id, status) in out.getvalue()


def test_resume_thread_runs_in_the_callers_profile_context():
    run_id, _ = _stored_run()
    engine = ResumeEngine()
    token = PROFILE.set("profile-b")
    try:
        assert Controls(engine).resume(run_id) == "resuming %s" % run_id
    finally:
        PROFILE.reset(token)

    assert engine.done.wait(5)
    assert engine.calls == [(run_id, "profile-b")]


def test_a_run_another_process_holds_reads_running_in_list_and_show():
    run_id, folder = _stored_run()
    controls = Controls(WorkflowEngine(host=ScriptedHost()))
    with bridge.run_lock(folder) as locked:  # the gateway's lock, seen from this CLI process
        assert locked
        assert "%s running" % run_id in controls.list_runs().splitlines()
        assert controls.show(run_id) == "workflow %s running" % run_id
    assert "%s unfinished" % run_id in controls.list_runs().splitlines()


def test_socket_run_of_a_missing_workflow_is_not_ok():
    controls = Controls(WorkflowEngine(host=ScriptedHost()))

    reply = controls.handle({"op": "run", "script": "no-such-saved-workflow"})

    assert reply["ok"] is False and reply["status"] == "failed" and reply["error"]


def test_skip_refuses_an_unknown_index_and_a_finished_agent():
    host, seen, box = HeldHost(hold={"slow"}), [], {}

    def on_progress(run_id, entries):
        seen.extend(entries)
        box["c"].feed(run_id, entries)

    engine = WorkflowEngine(host=host, on_progress=on_progress)
    controls = box["c"] = Controls(engine, host=host)
    thread, result = in_thread(engine.run, script(
        "const fast = await agent('f', {label: 'fast'})\nreturn {fast, slow: await agent('s', {label: 'slow'})}"),
        approved=True)
    assert host.started.wait(10)
    run_id = bridge.live()[0]
    assert wait_for(lambda: any(e.get("label") == "slow" for e in list(seen)), 10)

    assert isinstance(controls.skip(run_id, "999"), Refused)
    assert isinstance(controls.skip(run_id, "fast"), Refused)
    assert controls.skip(run_id, "slow") == "skipping slow in %s" % run_id
    thread.join(10)
    assert not thread.is_alive() and result["value"].status == "done"
