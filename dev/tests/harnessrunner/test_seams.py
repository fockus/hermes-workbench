"""Seams of harness-runner (design.md § Contract): the step contract, the harness CLIs (flags and
JSONL streams, from the recorded Task 2 fixtures — no real harness is started), Hermes'
PluginContext and kanban store, and the Memory Bank renderer."""

import dataclasses
import importlib
import inspect
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from hr_fakes import FIXTURES, FakeBin

ROOT = Path(__file__).resolve().parents[2]
REAL_HOME = Path(os.path.expanduser("~"))  # read before the autouse fixture moves HOME
SKILLS_ROOT = Path(os.environ.get("MB_SKILLS_ROOT") or REAL_HOME / ".claude" / "skills" / "memory-bank")

STEP_FIELDS = ("task_id", "role", "harness", "model", "effort", "prompt", "agent_type", "output_schema",
               "step_file", "cwd", "mb_path", "read_only", "network", "idle_timeout", "hard_timeout",
               "session_id", "lane", "risk")
RESULT_FIELDS = ("reply", "step_file", "session_id", "harness", "model", "effort", "auth_method", "structured",
                 "schema_errors", "tokens", "fallback_used", "exit_status")
# Flags the adapters rely on (SPIKE.md), per recorded `--help` page.
FLAGS = {
    "claude": ("-p", "--output-format", "--verbose", "--input-format", "--resume", "--session-id", "--model",
               "--effort", "--json-schema", "--permission-mode", "--settings", "--append-system-prompt", "--tools"),
    "codex_exec": ("--json", "--model", "--config", "--cd", "--sandbox", "--output-last-message", "--output-schema"),
    "codex_exec_resume": ("--json", "--config", "--output-schema"),
    "pi": ("--mode", "--provider", "--model", "--thinking", "--append-system-prompt", "--session-id", "--session",
           "--tools", "--extension"),
}
# First event carries the session id, the last one ends the run (SPIKE.md).
STREAMS = {"claude": ("system", "session_id", {"result"}),
           "codex": ("thread.started", "thread_id", {"turn.completed", "turn.failed"}),
           "pi": ("session", "id", {"agent_settled"})}


def spec_values(tmp_path, **overrides):
    values = {"task_id": "t1", "role": "reviewer", "harness": "claude-code", "model": "opus", "effort": "high",
              "prompt": "Review", "agent_type": "mb-reviewer", "output_schema": None, "step_file": tmp_path / "s.md",
              "cwd": tmp_path, "mb_path": tmp_path / ".memory-bank", "read_only": True, "network": False,
              "idle_timeout": None, "hard_timeout": 60, "session_id": None, "lane": "review", "risk": "low"}
    values.update(overrides)
    return values


def test_step_contract_types_are_frozen_dataclasses_with_the_design_fields(tmp_path):
    from harnessrunner import api

    assert tuple(f.name for f in dataclasses.fields(api.StepSpec)) == STEP_FIELDS
    assert tuple(f.name for f in dataclasses.fields(api.StepResult)) == RESULT_FIELDS
    spec = api.StepSpec(**spec_values(tmp_path))
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.model = "sonnet"


@pytest.mark.parametrize("field,value", [("harness", "gemini"), ("risk", "extreme"), ("effort", "turbo")])
def test_step_spec_with_an_unknown_choice_is_rejected(tmp_path, field, value):
    from harnessrunner import api

    with pytest.raises(ValueError, match=field):
        api.StepSpec(**spec_values(tmp_path, **{field: value}))


def test_a_fake_runner_satisfies_the_harness_runner_protocol():
    from harnessrunner import api

    class FakeRunner:
        def run_step(self, step): return None
        def send(self, task_id, text, mode): return None
        def stop(self, task_id): return None
        def resume(self, task_id): return None

    class NoResume:
        def run_step(self, step): return None

    assert isinstance(FakeRunner(), api.HarnessRunner)
    assert not isinstance(NoResume(), api.HarnessRunner)
    assert list(inspect.signature(api.HarnessRunner.send).parameters) == ["self", "task_id", "text", "mode"]


def test_the_plugin_exports_the_contract_and_a_register_entry_point():
    import harnessrunner
    from harnessrunner import api

    assert (harnessrunner.StepSpec, harnessrunner.StepResult, harnessrunner.HarnessRunner) == (
        api.StepSpec, api.StepResult, api.HarnessRunner)
    assert list(inspect.signature(harnessrunner.register).parameters) == ["ctx"]
    manifest = (ROOT / "harnessrunner" / "plugin.yaml").read_text()
    assert "name: harness-runner" in manifest.splitlines()


@pytest.mark.parametrize("page", sorted(FLAGS))
def test_flags_the_adapters_use_exist_in_the_recorded_help(page):
    text = (FIXTURES / "help" / (page + ".txt")).read_text()
    missing = [flag for flag in FLAGS[page] if not re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(flag), text)]
    assert missing == []


@pytest.mark.parametrize("path", sorted((FIXTURES / "streams").glob("*/*.jsonl")), ids=lambda p: p.parent.name
                         + "/" + p.stem)
def test_recorded_streams_parse_into_a_session_id_and_an_end_event(path):
    events = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    first_type, id_key, end_types = STREAMS[path.parent.name]

    assert events[0]["type"] == first_type and events[0][id_key]
    assert events[-1]["type"] in end_types


def test_fake_harness_replays_a_fixture_and_records_argv_and_env(tmp_path):
    fakes = FakeBin(tmp_path / "bin")
    codex = fakes.install("codex", stream="resume_steer")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MB_PATH": "/abs/bank"}

    proc = subprocess.run([str(codex), "exec", "resume", "--json", "tid", "go"], env=env, capture_output=True,
                          text=True, timeout=30)

    assert proc.stdout == (FIXTURES / "streams" / "codex" / "resume_steer.jsonl").read_text()
    [call] = fakes.log("codex")
    assert call["argv"] == ["exec", "resume", "--json", "tid", "go"]
    assert call["env"]["MB_PATH"] == "/abs/bank" and "OPENAI_API_KEY" not in call["env"]


def test_hermes_plugin_context_offers_tool_and_cli_registration():
    context = importlib.import_module("hermes_cli.plugins_context").PluginContext

    tool = list(inspect.signature(context.register_tool).parameters)
    cli = list(inspect.signature(context.register_cli_command).parameters)
    assert tool[:5] == ["self", "name", "toolset", "schema", "handler"]
    assert cli[:5] == ["self", "name", "help", "setup_fn", "handler_fn"]


def test_hermes_kanban_store_offers_heartbeat_and_comments():
    kanban_db = importlib.import_module("hermes_cli.kanban_db")

    beat = inspect.signature(kanban_db.heartbeat_claim).parameters
    comment = list(inspect.signature(kanban_db.add_comment).parameters)
    assert list(beat)[:2] == ["conn", "task_id"] and "ttl_seconds" in beat
    assert comment == ["conn", "task_id", "author", "body"]


def test_mb_agent_render_is_reachable_through_the_skills_root():
    render = SKILLS_ROOT / "scripts" / "mb-agent-render.py"

    assert render.is_file(), "mb-agent-render.py not found under %s" % SKILLS_ROOT
    usage = render.read_text()
    assert "--host" in usage and "--skill-dir" in usage


def test_a_step_spec_without_network_defaults_to_network_on(tmp_path):
    from harnessrunner import api

    values = spec_values(tmp_path)
    del values["network"]

    assert api.StepSpec(**values).network is None
