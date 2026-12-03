"""workflows.agents.HermesAgentHost with a fake hermes-subagents API (spec workflow-engine Task 6: REQ-007, REQ-009,
REQ-028, REQ-029, REQ-030; the agent-host-abort contract of WE-CORE)."""

import json
import os
import threading
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path

import pytest
from wf_contract_run import script

from workflows.agents import HermesAgentHost
from workflows.engine import REDACTED, WorkflowEngine

VERDICT = {"type": "object", "required": ["verdict"],
           "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]}}}
SECRET = "sk-ant-api03-" + "B" * 40


@dataclass(frozen=True)
class Result:  # subagents.api.AgentResult's fields
    line: str
    status: str
    step_file: Path | None
    subagent_id: str | None


class FakeAPI:
    """Records every ``spawn``; ``behave(prompt)`` returns ``(status, answer)`` or raises."""

    def __init__(self, folder: Path, behave=None):
        self.folder, self.behave = folder, behave
        self.calls: list[dict] = []
        self.cwds: list = []
        self.lock = threading.Lock()

    def factory(self, cwd):
        self.cwds.append(cwd)
        return self

    def spawn(self, agent_type, prompt, **kw):
        with self.lock:
            self.calls.append({"agent_type": agent_type, "prompt": prompt, **kw})
            n = len(self.calls)
        status, answer = self.behave(prompt) if self.behave else ("done", "answer %d" % n)
        self.folder.mkdir(parents=True, exist_ok=True)
        step = self.folder / ("step-%d.md" % n)
        step.write_text("## Summary\nshort\n\n## Full answer\n%s\n" % answer, encoding="utf-8")
        return Result(answer.splitlines()[0] if answer else "", status, step, "sa-%d" % n)


def _host(tmp_path, behave=None, **kw):
    api = FakeAPI(tmp_path / "steps", behave)
    return api, HermesAgentHost(api=api.factory, **kw)


def _req(n=1, prompt="do it", **kw):
    return {"agentId": "wf-run/wf-agent-%d" % n, "index": n, "prompt": prompt, "label": "a%d" % n,
            "agentType": "general-purpose", **kw}


def test_spawn_passes_type_model_effort_and_leaves_absent_options_to_the_definition(tmp_path):
    api, host = _host(tmp_path)

    typed = host.spawn(_req(1, "review", agentType="mb-reviewer", model="opus", effort="high", runId="run-A"))
    plain = host.spawn(_req(2, "plain"))

    assert typed == {"ok": True, "text": "answer 1"} and plain["ok"] is True
    first, second = api.calls
    assert (first["agent_type"], first["model"], first["effort"]) == ("mb-reviewer", "opus", "high")
    assert (first["root_task"], second["root_task"]) == ("run-A", "workflows") and first.get("schema") is None
    assert (second["agent_type"], second["model"], second["effort"]) == ("general-purpose", None, None)


def test_a_failed_api_run_fails_the_agent_with_its_masked_line(tmp_path):
    pytest.importorskip("agent.redact")
    api, host = _host(tmp_path, lambda p: ("failed", "Unknown agent type 'nope' (key %s)" % SECRET))

    out = host.spawn(_req(1, agentType="nope"))

    assert out["ok"] is False and "nope" in out["error"] and SECRET not in out["error"]


def test_schema_answer_invalid_once_then_valid_is_the_valid_json_after_two_spawns(tmp_path):
    long = "word " * 6000  # past engine.SCAN_CHARS: an answer is masked, never cut
    answers = iter(['{"verdict": "unknown"}', 'Here: ' + json.dumps({"verdict": "pass", "notes": long, "password": "hunter2x"})])
    api, host = _host(tmp_path, lambda p: ("done", next(answers)))

    out = host.spawn(_req(1, "judge", schema=VERDICT))

    assert out["ok"] is True and json.loads(out["text"]) == {"verdict": "pass", "notes": long, "password": REDACTED}
    assert len(api.calls) == 2 and api.calls[0]["schema"] == VERDICT
    assert "verdict" in api.calls[1]["prompt"] and api.calls[1]["prompt"].startswith("judge")


def test_schema_answer_invalid_three_times_fails_with_the_reason_after_three_spawns(tmp_path):
    answers = iter([("done", "not the object you asked for")] + [("failed", "schema errors: VERDICT-MISSING-7")] * 2)
    api, host = _host(tmp_path, lambda p: next(answers))

    out = host.spawn(_req(1, "judge", schema=VERDICT))

    assert out["ok"] is False and out["error"].startswith("schema: ") and "VERDICT-MISSING-7" in out["error"]
    assert len(api.calls) == 3 and "VERDICT-MISSING-7" in api.calls[2]["prompt"]


def test_gate_nonzero_exit_fails_with_its_output(tmp_path):
    _, host = _host(tmp_path)

    bad = host.gate("echo GATE-OUT-42; exit 3", str(tmp_path))
    good = host.gate("pwd", str(tmp_path))

    assert bad["ok"] is False and "GATE-OUT-42" in bad["output"]
    assert good == {"ok": True, "output": good["output"]} and str(tmp_path.resolve()) in good["output"]


def _gone(pid: int, wait: float = 3.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_gate_past_its_timeout_is_killed_with_its_children(tmp_path):
    _, host = _host(tmp_path, gate_timeout=0.5)
    pids = tmp_path / "pids"

    started = time.monotonic()
    out = host.gate("echo $$ > %s; sleep 30 & echo $! >> %s; wait" % (pids, pids), str(tmp_path))

    assert time.monotonic() - started < 5
    assert out["ok"] is False and "timed out" in out["output"]
    assert all(_gone(int(pid)) for pid in pids.read_text().split())


@pytest.mark.parametrize("end", ["exit 3", "sleep 30"])
def test_gate_output_is_read_in_bounded_memory_and_masked_before_its_tail_is_cut(tmp_path, end):
    pytest.importorskip("agent.redact")
    _, host = _host(tmp_path, gate_timeout=3)
    flood = "head -c 30000000 /dev/zero | tr '\\0' x; echo; printf 'password=%s\\n' \"$(head -c 1499 /dev/zero | tr '\\0' Q)\"; " + end
    tracemalloc.start()
    try:
        out, peak = host.gate(flood, str(tmp_path)), tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert out["ok"] is False and "password=" in out["output"] and "Q" * 50 not in out["output"]
    assert len(out["output"]) <= 1500 and peak < 5_000_000


def test_abort_before_the_spawn_registers_cancels_that_spawn(tmp_path):
    api, host = _host(tmp_path)

    host.abort("wf-run/wf-agent-1")
    out = host.spawn(_req(1))

    assert out["ok"] is False and out["skipped"] is True and api.calls == []
    assert host.spawn(_req(2))["ok"] is True


def test_abort_releases_the_spawn_while_the_child_is_still_running(tmp_path):
    release = threading.Event()
    api, host = _host(tmp_path, lambda p: (release.wait(10), ("done", "late"))[1])
    results: list = []
    worker = threading.Thread(target=lambda: results.append(host.spawn(_req(1))))
    worker.start()
    while not api.calls:
        time.sleep(0.01)

    started = time.monotonic()
    host.abort("wf-run/wf-agent-1")
    worker.join(2)  # the spawn returns without waiting for the child (REQ-025: skip releases the agent)

    assert time.monotonic() - started < 1 and not worker.is_alive()
    assert results[0]["ok"] is False and results[0]["skipped"] is True
    release.set()  # the child ends on its own; its answer is dropped and nothing is left marked aborted
    assert host.spawn(_req(1))["ok"] is True


def test_a_crash_inside_the_api_call_is_that_agents_failure(tmp_path):
    def crash(prompt):
        raise RuntimeError("provider down")

    api, host = _host(tmp_path, crash)

    out = host.spawn(_req(1))

    assert out["ok"] is False and "RuntimeError: provider down" in out["error"]


def test_resume_is_a_fresh_spawn_carrying_the_last_answer(tmp_path):
    api, host = _host(tmp_path, lambda p: ("done", "ANSWER-ONE" if "second" not in p else "ANSWER-TWO"))
    host.spawn(_req(1, "first task", agentType="mb-reviewer", effort="low"))

    out = host.resume("wf-run/wf-agent-1", "second round")

    assert out == {"ok": True, "text": "ANSWER-TWO"}
    again = api.calls[1]
    assert (again["agent_type"], again["effort"]) == ("mb-reviewer", "low")
    assert all(s in again["prompt"] for s in ("first task", "ANSWER-ONE", "second round"))
    assert host.resume("wf-run/wf-agent-9", "x")["ok"] is False


def test_abort_of_a_running_resume_cancels_it(tmp_path):
    api, host = _host(tmp_path, lambda p: (host.abort("wf-run/wf-agent-1") if "again" in p else None, ("done", "a"))[1])
    host.spawn(_req(1, "first"))

    out = host.resume("wf-run/wf-agent-1", "again")

    assert out["ok"] is False and out["skipped"] is True and len(api.calls) == 2


def test_abort_of_a_resume_before_it_is_marked_live_cancels_it(tmp_path):
    api = FakeAPI(tmp_path / "steps")
    resuming = []

    def factory(cwd):  # the host builds the API after its cancel check: abort lands in that window
        if resuming:
            host.abort("wf-run/wf-agent-1")
        return api.factory(cwd)

    host = HermesAgentHost(api=factory)
    host.spawn(_req(1, "first"))
    resuming.append(True)

    out = host.resume("wf-run/wf-agent-1", "again")

    assert out["ok"] is False and out["skipped"] is True and len(api.calls) == 1


def test_engine_run_gives_null_for_a_skipped_and_a_failed_agent_while_a_sibling_finishes(tmp_path):
    pytest.importorskip("agent.redact")
    ids: dict = {}

    class Spy(HermesAgentHost):
        def spawn(self, req):
            ids[req["prompt"]] = req["agentId"]
            return super().spawn(req)

    def behave(prompt):
        if "SKIP-STEP" in prompt:
            host.abort(ids[prompt])
            return "done", "too late"
        return ("failed", "it broke") if "FAIL-STEP" in prompt else ("done", "fine")

    api = FakeAPI(tmp_path / "steps", behave)
    host = Spy(api=api.factory)
    engine = WorkflowEngine(host=host)
    assert engine.available(), "node is not on PATH"
    body = """const r = await parallel([
  () => agent('SKIP-STEP', {label: 'skip'}),
  () => agent('FAIL-STEP', {label: 'fail'}),
  () => agent('sibling', {label: 'sib'}),
])
return {marks: r.map(x => x === null ? 'NULL' : x)}"""

    summary = engine.run(script(body), entry="user", approved=True)

    assert summary.status == "done", summary.text
    value = json.loads(summary.result_path.read_text())["value"]
    assert value["marks"] == ["NULL", "NULL", "fine"]
