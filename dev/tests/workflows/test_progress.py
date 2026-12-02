"""The live progress card and the Mermaid diagram (workflow-engine REQ-023, REQ-037): pure consumers of the
runner's progress entries. Unit tests drive a fake clock and timer; the integration tests use the real runner."""

import os
import signal
import threading
import time

import pytest
from wf_contract_run import runner_pids, script
from wf_fakes import ScriptedHost

from workflows.diagram import mermaid
from workflows.engine import WorkflowEngine
from workflows.progress import Card

SECRET = "sk-ant-api03-" + "Q" * 40


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeTimer:
    """threading.Timer's surface; the test fires it."""
    made: list = []

    def __init__(self, delay, fn):
        self.delay, self.fn, self.started, self.cancelled = delay, fn, False, False
        FakeTimer.made.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.fn()


class Handle:
    def __init__(self, log, text, at):
        self.log = log
        log.append(("post", at(), text))
        self.at = at

    def edit(self, text):
        self.log.append(("edit", self.at(), text))
        return self


def _agent(index, label, state="start", **kw):
    return {"type": "workflow_agent", "index": index, "label": label, "state": state, "agentId": "wf-agent-%d" % index,
            **kw}


@pytest.fixture
def card_parts():
    FakeTimer.made = []
    clock, log = Clock(), []
    return clock, log, (lambda text: Handle(log, text, clock))


def _card(clock, post, **kw):
    return Card(post, run_id="wf-1", clock=clock, timer=FakeTimer, mask=kw.pop("mask", lambda s: s), **kw)


def test_burst_of_events_updates_no_closer_than_three_seconds(card_parts):
    clock, log, post = card_parts
    card = _card(clock, post)
    for n in range(50):
        clock.now = n * 0.02
        card.feed([_agent(n, "burst-%d" % n)])
    assert [kind for kind, _, _ in log] == ["post"]
    assert len([t for t in FakeTimer.made if t.started]) == 1
    clock.now = 3.0
    FakeTimer.made[0].fire()
    assert [kind for kind, _, _ in log] == ["post", "edit"]
    assert log[1][1] - log[0][1] >= 3.0
    assert "burst-49" in log[1][2]
    clock.now = 3.5
    card.feed([_agent(50, "late")])
    assert len(log) == 2 and FakeTimer.made[-1].delay == pytest.approx(2.5)


def test_card_is_one_message_edited_in_place(card_parts):
    clock, log, post = card_parts
    card = _card(clock, post)
    card.feed([_agent(0, "one")])
    clock.now = 4.0
    card.feed([_agent(0, "one", "done", tokens=3)])
    card.close("done")
    assert [kind for kind, _, _ in log] == ["post", "edit", "edit"]
    assert log[-1][2].splitlines()[0] == "workflow wf-1 done"
    assert all(t.cancelled or not t.started for t in FakeTimer.made)


def test_card_without_edit_handle_reposts_throttled(card_parts):
    clock, _, _ = card_parts
    posts = []
    card = _card(clock, lambda text: posts.append((clock(), text)))
    card.feed([_agent(0, "one")])
    clock.now = 1.0
    card.feed([_agent(1, "two")])
    assert len(posts) == 1
    clock.now = 3.0
    FakeTimer.made[-1].fire()
    assert len(posts) == 2 and "two" in posts[1][1]
    card.close("done")
    assert len(posts) == 3


def test_token_like_string_in_a_log_line_is_masked(card_parts):
    pytest.importorskip("agent.redact", reason="the Hermes redactor agent.redact is not importable")
    clock, log, post = card_parts
    card = Card(post, run_id="wf-1", clock=clock, timer=FakeTimer)
    card.feed([{"type": "workflow_log", "message": "key is %s" % SECRET}, _agent(0, "agent %s" % SECRET)])
    assert SECRET not in log[0][2]
    assert "key is" in log[0][2]


def test_card_shows_phases_agents_tokens_and_log_lines(card_parts):
    clock, log, post = card_parts
    card = _card(clock, post)
    card.feed([{"type": "workflow_phase", "index": 0, "title": "Plan"},
               _agent(0, "plan-a", "done", tokens=5, model="m-x", phaseIndex=0, phaseTitle="Plan"),
               {"type": "workflow_phase", "index": 1, "title": "Build"},
               _agent(1, "build-b", "error", error="boom", tokens=2, phaseIndex=1, phaseTitle="Build")]
              + [{"type": "workflow_log", "message": "line %d" % n} for n in range(7)])
    text = card.render()
    lines = text.splitlines()
    assert lines[0] == "workflow wf-1 running"
    assert lines.index("[Plan]") < lines.index("[Build]")
    assert "plan-a · done · 5 tokens · m-x" in lines
    assert any(line.startswith("build-b · failed (null) · 2 tokens") for line in lines)
    assert "tokens: 7" in lines
    assert "line 1" not in lines and all("line %d" % n in lines for n in range(2, 7))
    assert len(card.entries) == 11


def test_card_is_at_most_3500_characters(card_parts):
    clock, _, post = card_parts
    card = _card(clock, post)
    card.feed([_agent(n, "agent-%d-%s" % (n, "x" * 80)) for n in range(200)] + [{"type": "workflow_log", "message": "tail"}])
    text = card.render()
    assert len(text) <= 3500
    assert "tokens: 0" in text and "tail" in text


def test_diagram_has_every_phase_and_agent_and_marks_the_failed_one_null():
    entries = [_agent(0, "loose", "done"),
               {"type": "workflow_phase", "index": 0, "title": "Plan"},
               _agent(1, "plan-a", "done", phaseIndex=0, phaseTitle="Plan"),
               {"type": "workflow_phase", "index": 1, "title": "Build"},
               _agent(2, "build-b", "start", phaseIndex=1, phaseTitle="Build"),
               _agent(3, "build-c", "start", phaseIndex=1),
               _agent(2, "build-b", "done", phaseIndex=1, phaseTitle="Build"),
               _agent(3, "build-c", "error", error="boom", phaseIndex=1)]
    text = mermaid(entries, mask=lambda s: s)
    lines = [line.strip() for line in text.splitlines()]
    assert lines[0] == "flowchart TD"
    subgraphs = [line for line in lines if line.startswith("subgraph")]
    assert len(subgraphs) == 3 and "Plan" in subgraphs[1] and "Build" in subgraphs[2]
    assert [line for line in lines if line.startswith("a")] == [
        'a0["loose"]', 'a1["plan-a"]', 'a2["build-b"]', 'a3["build-c · null"]']
    assert lines.count("end") == 3
    assert [line for line in lines if "-->" in line] == ["g0 --> p0", "p0 --> p1"]


def test_diagram_escapes_a_label_with_quotes_and_brackets():
    text = mermaid([_agent(0, 'say "hi" [x] | y\nz')], mask=lambda s: s)
    node = next(line.strip() for line in text.splitlines() if line.strip().startswith("a0"))
    inner = node[len('a0["'):-len('"]')]
    assert node.startswith('a0["') and node.endswith('"]')
    assert not any(c in inner for c in '"[]|\n')
    assert "say" in inner and "hi" in inner and "z" in inner


@pytest.fixture
def no_runner_left():
    yield
    deadline = time.monotonic() + 3
    while runner_pids() and time.monotonic() < deadline:
        time.sleep(0.05)
    left = runner_pids()
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, "runner processes outlived their run: %s" % left


def test_engine_progress_drives_the_card_and_the_diagram(no_runner_left):
    updates, lock = [], threading.Lock()

    class Recorder:
        def edit(self, text):
            with lock:
                updates.append((time.monotonic(), text))
            return self

    def post(text):
        with lock:
            updates.append((time.monotonic(), text))
        return Recorder()

    card = Card(post)
    host = ScriptedHost(on_spawn=lambda req: time.sleep(0.6))
    body = "phase('Draft')\nlog('LOG-MARK')\n" + "\n".join(
        "await agent('step %d', {label: 'card-%d'})" % (n, n) for n in range(1, 8))
    summary = WorkflowEngine(host=host, on_progress=lambda rid, e: card.feed(e)).run(
        script(body + "\nreturn 'ok'", phases=("Draft",)), approved=True)
    card.close(summary.status)
    assert summary.status == "done", summary.text
    assert len(updates) >= 3
    gaps = [b[0] - a[0] for a, b in zip(updates[:-2], updates[1:-1])]
    assert all(g >= 2.9 for g in gaps), gaps
    last = updates[-1][1]
    for needle in ("Draft", "LOG-MARK", "tokens", *("card-%d" % n for n in range(1, 8))):
        assert needle in last

    failing = Card(lambda text: None)
    host = ScriptedHost(answers={"bad": {"ok": False, "error": "boom"}})
    WorkflowEngine(host=host, on_progress=lambda rid, e: failing.feed(e)).run(
        script("phase('Build')\nawait agent('g', {label: 'good'})\nreturn await agent('b', {label: 'bad'})",
               phases=("Build",)), approved=True)
    failing.close("done")
    diagram = mermaid(failing.entries)
    assert any("bad" in line and "null" in line for line in diagram.splitlines())
    assert "Build" in diagram and "good" in diagram


def test_a_clipped_label_drops_its_cut_word_on_the_card_and_the_diagram():
    label = "clone https://deploy:hunter2se…"  # the runner's default label, cut before the URL's '@'
    entries = [{"type": "workflow_agent", "index": 0, "label": label, "state": "start", "agentId": "wf-agent-0"}]
    card = Card(lambda text: None, run_id="wf-1", mask=lambda text: text)
    card.feed(entries)

    shown = card.render() + mermaid(entries, mask=lambda text: text)

    assert "hunter" not in shown and "deploy:" not in shown
    assert "clone …" in card.render()
