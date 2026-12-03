"""A failed agent's error in result.json and the summary, and the run id on every spawn (workflow-engine
REQ-009, REQ-028, REQ-029; the limiter root of hermes-subagents). Real runner, fake host."""

import json
import os
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from wf_contract_run import runner_pids, script
from wf_fakes import ScriptedHost

from workflows.agents import HermesAgentHost
from workflows.engine import ERROR_CHARS, SUMMARY_CHARS, WorkflowEngine

SECRET = "sk-ant-api03-" + "C" * 40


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


def _record(summary):
    return json.loads(summary.result_path.read_text(encoding="utf-8"))


def _errors_line(text):
    return next((line for line in text.splitlines() if line.startswith("agent errors: ")), None)


def test_failed_agent_error_is_stored_in_result_json_and_summary():
    host = ScriptedHost(answers={"codex-step": {"ok": False, "error": "harness-runner not installed: x"}})

    summary = _run(WorkflowEngine(host=host), script(
        "const [a, b] = await parallel([() => agent('c', {label: 'codex-step'}), () => agent('s', {label: 'sib'})])\n"
        "return {a, b}"))

    record = _record(summary)
    assert summary.status == "done", summary.text
    assert record["errors"] == {"codex-step": "harness-runner not installed: x"}
    assert record["value"]["a"] is None and record["value"]["b"].startswith("answer-")
    assert _errors_line(summary.text) == "agent errors: codex-step: harness-runner not installed: x"
    assert summary.text.splitlines()[1].startswith("agent errors: ")


class _FailingGate(ScriptedHost):
    def gate(self, command, cwd=None):
        return {"ok": False, "output": "GATE-OUT-42"}


def test_gate_output_is_the_agents_stored_error():
    host = _FailingGate()

    summary = _run(WorkflowEngine(host=host), script("return await agent('g', {label: 'gated', gate: 'false'})"))

    assert _record(summary)["errors"] == {"gated": "GATE-OUT-42"}


def test_agent_error_with_a_secret_is_masked():
    pytest.importorskip("agent.redact", reason="engine.py withholds errors when agent.redact is not importable")
    host = ScriptedHost(answers={"leaky": {"ok": False, "error": "auth failed for key %s" % SECRET}})

    summary = _run(WorkflowEngine(host=host), script("return await agent('l', {label: 'leaky'})"))

    stored = _record(summary)["errors"]["leaky"]
    assert SECRET not in stored and "auth failed" in stored
    assert SECRET not in summary.text and "auth failed" in _errors_line(summary.text)


def test_many_agent_errors_keep_the_summary_bounded():
    answers = {"agent-%02d" % i: {"ok": False, "error": "E%02d " % i + "x" * 400} for i in range(40)}

    summary = _run(WorkflowEngine(host=ScriptedHost(answers=answers)), script(
        "return await parallel(Array.from({length: 40}, (_, i) => "
        "() => agent('p' + i, {label: 'agent-' + String(i).padStart(2, '0')})))"))

    record = _record(summary)
    assert len(record["errors"]) == 40
    assert all(len(text) <= ERROR_CHARS for text in record["errors"].values())
    assert len(summary.text) <= SUMMARY_CHARS
    assert len(_errors_line(summary.text)) <= ERROR_CHARS


def test_every_spawn_request_carries_the_run_id():
    host, gate, box = ScriptedHost(), threading.Barrier(2, timeout=20), {}
    host.on_spawn = lambda req: gate.wait() if req["label"] == "first" else None
    engine = WorkflowEngine(host=host)
    body = "await agent('x', {label: 'first'})\nreturn await agent('y', {label: 'second'})"

    threads = [threading.Thread(target=lambda k=k: box.update({k: _run(engine, script(body))})) for k in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    ids = {box["a"].run_id, box["b"].run_id}
    assert len(ids) == 2 and len(host.spawns) == 4
    for req in host.spawns:
        assert req["runId"] in ids and req["agentId"].startswith(req["runId"] + "/")


@dataclass(frozen=True)
class _Result:  # subagents.api.AgentResult's fields
    line: str
    status: str
    step_file: Path | None
    subagent_id: str | None


class _FakeAPI:
    def __init__(self):
        self.kwargs: list[dict] = []

    def factory(self, cwd):
        return self

    def spawn(self, agent_type, prompt, **kw):
        self.kwargs.append(kw)
        return _Result("ok", "done", None, "sa-1")


def test_hermes_host_uses_the_run_id_as_root_task(tmp_path):
    api = _FakeAPI()
    engine = WorkflowEngine(host=HermesAgentHost(api=api.factory, cwd=str(tmp_path)))

    summary = _run(engine, script("await agent('one')\nreturn await agent('two')"))

    assert summary.status == "done", summary.text
    assert [kw["root_task"] for kw in api.kwargs] == [summary.run_id, summary.run_id]


def test_a_secret_in_agent_labels_is_masked_and_masked_twins_both_kept():
    pytest.importorskip("agent.redact", reason="engine.py withholds errors when agent.redact is not importable")
    twin = "sk-ant-api03-" + "C" * 19 + "E" + "C" * 20
    labels = ["key " + SECRET, "key " + twin]
    host = ScriptedHost(answers={label: {"ok": False, "error": "E%d" % i} for i, label in enumerate(labels)})

    summary = _run(WorkflowEngine(host=host), script(
        "await agent('a', {label: %s})\nreturn await agent('b', {label: %s})" % tuple(map(json.dumps, labels))))

    stored = summary.result_path.read_text(encoding="utf-8")
    assert SECRET not in stored and twin not in stored and SECRET not in summary.text
    assert sorted(_record(summary)["errors"].values()) == ["E0", "E1"]


def test_a_suffixed_key_never_overwrites_another_label():
    host = ScriptedHost(answers={"build#2": {"ok": False, "error": "E-first"}, "build": {"ok": False, "error": "E-b"}})

    summary = _run(WorkflowEngine(host=host), script(
        "await agent('a', {label: 'build#2'})\nawait agent('b', {label: 'build'})\n"
        "return await agent('c', {label: 'build'})"))

    errors = _record(summary)["errors"]
    assert errors["build#2"] == "E-first" and errors["build"] == "E-b"
    assert sorted(errors.values()) == ["E-b", "E-b", "E-first"]


def test_a_multiline_agent_error_stays_on_the_summarys_errors_line():
    host = ScriptedHost(answers={"ml": {"ok": False, "error": "line one\nline two"}})

    summary = _run(WorkflowEngine(host=host), script("return await agent('m', {label: 'ml'})"))

    assert _errors_line(summary.text) == "agent errors: ml: line one line two"
