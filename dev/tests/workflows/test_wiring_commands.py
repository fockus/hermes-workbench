"""The /workflow command, saved-workflow commands and ``hermes workflow`` (spec workflow-engine Task 16: REQ-006,
REQ-025)."""

import json
import threading
import time
from pathlib import Path

import pytest
from wf_contract_harness import RecordingContext, Surface
from wf_contract_run import reap_runners, script
from wf_fakes import FakeApi

from workflows import register
from workflows.agents import HermesAgentHost
from workflows.controls import USAGE
from workflows.store import RunStore

ASKED = "use a workflow to review this"
STEPS = "\n".join("r.push(await agent('prompt %d', {label: 's%d'}))" % (n, n) for n in range(1, 5))
FOUR = script("const r = []\n" + STEPS + "\nreturn r", name="four")
UNKNOWN = "wf-20260101-000000-abcdef"


@pytest.fixture(autouse=True)
def no_runner_left():
    yield
    reap_runners()


def _saved(folder: Path, name: str, body: str = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    body = body or "await agent('from-%s', {label: 'saved'})\nreturn 'ok'" % name
    (folder / ("%s.js" % name)).write_text(script(body, name=name), encoding="utf-8")


def _setup(tmp_path, behave=None):
    api = FakeApi(tmp_path / "steps", behave)
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    ctx = RecordingContext(cwd=project)
    register(ctx, make_host=lambda cwd: HermesAgentHost(api=api.factory, cwd=cwd))
    return api, ctx, Surface(ctx)


def _tool(ctx, args, session="s1"):
    return json.loads(ctx.call_tool("workflow", args, session=session))


def test_list_with_no_runs_show_of_an_unknown_run_and_a_bad_verb_answer_without_raising(tmp_path):
    api, ctx, surface = _setup(tmp_path)

    listed = surface.command("REQ-025", "workflow", "list")
    shown = surface.command("REQ-025", "workflow", "show " + UNKNOWN)
    bad = surface.command("REQ-025", "workflow", "frobnicate now")
    bare = surface.command("REQ-025", "workflow")

    assert listed == "no workflow runs" and shown == "no run " + UNKNOWN
    assert bad == USAGE and bare == USAGE and not api.calls


def test_saved_workflows_from_the_project_and_the_hermes_home_get_commands_that_run_them(tmp_path, wf_home):
    _saved(tmp_path / "project" / ".claude" / "workflows", "review-changes")
    _saved(wf_home / "workflows", "nightly-audit")
    api, ctx, surface = _setup(tmp_path)

    first = surface.command("REQ-006", "review-changes")
    second = surface.command("REQ-006", "nightly-audit")

    assert api.with_prompt("from-review-changes") and api.with_prompt("from-nightly-audit")
    assert "done" in first and "done" in second  # no opt-in word was said: a command is a trusted entry


def test_templates_get_no_command_and_a_saved_workflow_named_workflow_is_skipped(tmp_path):
    _saved(tmp_path / "project" / ".hermes" / "workflows", "workflow")
    _saved(tmp_path / "project" / ".hermes" / "workflows", "my flow")
    api, ctx, surface = _setup(tmp_path)

    assert not {"chain", "route", "parallel", "orchestrate", "evaluate"} & set(ctx.commands)
    assert "my flow" not in ctx.commands and "my-flow" not in ctx.commands
    assert surface.command("REQ-025", "workflow", "nonsense") == USAGE  # still the controls, not the saved file
    assert not api.calls


def test_a_user_workflow_that_shadows_a_template_name_gets_a_command(tmp_path):
    _saved(tmp_path / "project" / ".agents" / "workflows", "chain")
    api, ctx, surface = _setup(tmp_path)

    surface.command("REQ-006", "chain")

    assert api.with_prompt("from-chain")


def test_command_arguments_reach_the_script_as_json_or_as_text(tmp_path):
    _saved(tmp_path / "project" / ".claude" / "workflows", "echo", "return args")
    api, ctx, surface = _setup(tmp_path)

    as_json = surface.command("REQ-006", "echo", '{"k": 1}')
    as_text = surface.command("REQ-006", "echo", "hello there")
    none = surface.command("REQ-006", "echo", "")

    assert 'value: {"k": 1}' in as_json and 'value: "hello there"' in as_text and "value: null" in none


def test_a_failing_saved_run_answers_with_its_status_line(tmp_path):
    _saved(tmp_path / "project" / ".claude" / "workflows", "broken", "throw new Error('boom')")
    api, ctx, surface = _setup(tmp_path)

    out = surface.command("REQ-006", "broken")

    assert "failed" in out and "boom" in out


def test_the_cli_lists_and_shows_runs_through_the_controls(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    surface.user_turn(ASKED)
    run_id = _tool(ctx, {"script": FOUR})["run_id"]

    listed = surface.cli("REQ-025", "list")
    shown = surface.cli("REQ-025", "show", run_id)
    missing = surface.cli("REQ-025", "show", UNKNOWN)

    assert "%s done" % run_id in listed and "workflow %s done" % run_id in shown and "no run" in missing


def test_a_live_run_is_listed_shown_and_stopped_then_an_unfinished_one_is_resumed(tmp_path):
    release, started = threading.Event(), threading.Event()

    def behave(prompt, kw):
        if "prompt 1" in prompt and not release.is_set():
            started.set()
            release.wait(20)
        return "done", "answer for " + prompt

    api, ctx, surface = _setup(tmp_path, behave)
    surface.user_turn(ASKED)
    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(_tool(ctx, {"script": FOUR})), daemon=True)
    worker.start()
    assert started.wait(20)

    listed = surface.command("REQ-025", "workflow", "list")
    run_id = listed.split()[0]
    shown = surface.command("REQ-025", "workflow", "show " + run_id)
    stopped = surface.command("REQ-025", "workflow", "stop " + run_id)
    worker.join(10)  # the run ends at the stop, though its agent is still in the API call
    ended = not worker.is_alive()
    release.set()
    worker.join(20)

    assert listed == "%s running" % run_id and shown == "workflow %s running" % run_id
    assert stopped == "stopping " + run_id and ended and outcome["status"] == "stopped"

    done = _tool(ctx, {"script": FOUR})
    folder = RunStore().folder(done["run_id"])
    journal = folder / "journal.jsonl"
    keep = [line for line in journal.read_text().splitlines() if json.loads(line)["index"] < 2]
    journal.write_text("".join(line + "\n" for line in keep))
    (folder / "result.json").unlink()
    before = len(api.calls)

    answer = surface.command("REQ-025", "workflow", "resume " + done["run_id"])
    deadline = time.monotonic() + 20
    while not (folder / "result.json").is_file() and time.monotonic() < deadline:
        time.sleep(0.1)

    assert answer == "resuming " + done["run_id"] and (folder / "result.json").is_file()
    assert len(api.calls) - before == 2  # the two settled agents are replayed, only the other two run


def test_skip_reaches_an_agent_of_a_run_the_tool_started_and_its_value_is_null(tmp_path):
    release, started = threading.Event(), threading.Event()

    def behave(prompt, kw):
        if "SLOW" in prompt:
            started.set()
            release.wait(20)
        return "done", "answer"

    api, ctx, surface = _setup(tmp_path, behave)
    surface.user_turn(ASKED)
    body = ("const r = await parallel([() => agent('fast', {label: 'fast'}), () => agent('SLOW', {label: 'slow'})])\n"
            "return {slow: r[1]}")
    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(_tool(ctx, {"script": script(body)})), daemon=True)
    worker.start()
    assert started.wait(20)
    time.sleep(0.5)  # the runner reports both agents started
    run_id = surface.command("REQ-025", "workflow", "list").split()[0]

    skipped = surface.command("REQ-025", "workflow", "skip %s slow" % run_id)
    refused = surface.command("REQ-025", "workflow", "skip %s nobody" % run_id)
    worker.join(10)  # released by the skip while the agent's API call is still blocked
    finished = not worker.is_alive()
    release.set()
    worker.join(20)

    assert finished

    assert skipped == "skipping slow in " + run_id and refused.startswith("no running agent nobody")
    assert outcome["status"] == "done" and '"slow": null' in outcome["text"]


def test_a_project_opened_after_the_plugin_loaded_gets_its_saved_workflow_commands(tmp_path):
    api, ctx, surface = _setup(tmp_path)
    later = tmp_path / "later"
    _saved(later / ".claude" / "workflows", "audit")
    assert "audit" not in ctx.commands
    ctx.cwd = later

    surface.fire("on_session_open", session_id="s2", platform="cli", reason="new")
    out = surface.command("REQ-006", "audit")

    assert "audit" in ctx.commands and api.with_prompt("from-audit") and "done" in out


def test_a_saved_file_named_workflow_in_any_case_never_replaces_the_workflow_command(tmp_path):
    _saved(tmp_path / "project" / ".claude" / "workflows", "Workflow")
    api, ctx, surface = _setup(tmp_path)

    answer = surface.command("REQ-025", "workflow", "nonsense")

    assert answer == USAGE and not api.calls


def test_a_saved_command_queues_an_agent_turn_of_the_same_session_when_the_host_can_inject(tmp_path):
    _saved(tmp_path / "project" / ".claude" / "workflows", "review-changes")
    api, ctx, surface = _setup(tmp_path)
    sent = []
    ctx.inject_message = lambda content, **kw: sent.append((content, kw)) or True

    out = surface.command("REQ-006", "review-changes", '{"k": 1}')

    assert not api.calls and len(sent) == 1 and "queued" in out
    content, kw = sent[0]
    assert "workflow" in content and '"name": "review-changes"' in content and '"args": {"k": 1}' in content
    assert kw["session_key"] is None


def test_a_saved_command_says_so_when_the_host_refuses_the_queued_turn(tmp_path):
    _saved(tmp_path / "project" / ".claude" / "workflows", "review-changes")
    api, ctx, surface = _setup(tmp_path)
    ctx.inject_message = lambda content, **kw: False

    out = surface.command("REQ-006", "review-changes")

    assert not api.calls and "not started" in out
