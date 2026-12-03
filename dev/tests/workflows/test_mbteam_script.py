"""The skill's real mb-team-track.js through the workflows plugin on fakes: mb-* agent types, the opt-in, the
scriptPath/prescan path and the review command (MBT-HERMESWF). No model call: a fake SubagentsAPI answers."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from wf_contract_harness import RecordingContext, Surface
from wf_contract_run import reap_runners
from wf_fakes import FakeApi

from workflows import register
from workflows.agents import HermesAgentHost
from workflows.engine import WorkflowEngine

SKILL = Path(os.environ.get("MB_TEAM_SKILL") or Path(__file__).resolve().parents[3] / "skill-memory-bank")
SCRIPT = SKILL / "workflows" / "mb-team-track.js"
ASKED = "run mb-team-track for track T1"
OK = {"status": "DONE", "summary": "done"}
ANSWERS = {  # marker in the prompt -> the answer of that role
    "You are the executor of": OK,
    "You are the plan-verifier": {"pass": True, "issues": []},
    "You are the final judge": {"decision": "GO", "rationale": "ok", "blocking": [], "backlog": [],
                                "commit_paths": ["a.py"], "orchestrator_checks": []},
}


class RegistryApi(FakeApi):
    """The fake API with the real subagents registry of the project, as SubagentsAPI has it."""

    def __init__(self, folder, project, behave):
        from subagents.registry import Registry

        super().__init__(folder, behave)
        self.registry = Registry(project, hermes_home=folder / "hh", home=folder / "home", skills_root=folder / "sk")


def _args(tree, rounds=0, command="cat < {prompt} > {out}", start="execute"):
    sha = re.search(r"SCRIPT_SHA = '([0-9a-f]{64})'", SCRIPT.read_text(encoding="utf-8")).group(1)
    role = lambda agent, model="m": {"agent": agent, "model": model, "effort": "low"}  # noqa: E731
    track = {"id": "T1", "start": start, "status": "dispatched", "size": "small", **role("mb-backend"),
             "verifier": role("plan-verifier"), "review_rounds": rounds, "fix": role("mb-backend"),
             "judge": role("mb-judge"), "wrapper": role("codex-reviewer"), "prompt": str(tree / "t.md"),
             "report": str(tree / "r.md"), "files": ["a.py"]}
    return {"topic": "t", "run": "20261123T000000Z", "bank": str(tree / "bank"), "tree": str(tree), "skill": str(SKILL),
            "team": "true", "gate": "true", "brief": str(tree / "brief.md"), "max_parallel": 1, "script_sha": sha,
            "review": {"model": "m", "effort": "low", "max_rounds": 2, "command": command, "template": "tpl.md"},
            "tracks": [track]}


def _behave(review="APPROVED"):
    def behave(prompt, kw):
        for marker, answer in ANSWERS.items():
            if marker in prompt:
                return "done", json.dumps(answer)
        assert "You run the cross-model review" in prompt, prompt[:80]
        return "done", json.dumps({"verdict": review, "file": "out.md", "findings": []})
    return behave


def _reviewer(tree, verdict):
    """A fake review wrapper that does what its prompt says: writes the review prompt, runs the command line from
    the prompt (``cat``: no model) and reads the verdict from the output file that command wrote."""
    out = tree / "bank" / "reports" / "t" / "T1-review" / "20261123T000000Z-execute-round1.out.md"
    plain = _behave()

    def behave(prompt, kw):
        if "You run the cross-model review" not in prompt:
            return plain(prompt, kw)
        command = re.search(r"^\s+(cd \S+ && .+)$", prompt, re.M).group(1)
        out.parent.mkdir(parents=True, exist_ok=True)
        (out.parent / "20261123T000000Z-execute-round1.prompt.md").write_text("VERDICT: %s\n" % verdict, encoding="utf-8")
        subprocess.run(command, shell=True, check=True)
        last = re.findall(r"^VERDICT: (.*)$", out.read_text(encoding="utf-8"), re.M)[-1]
        return "done", json.dumps({"verdict": last, "file": str(out), "findings": []})
    return behave


def _setup(tmp_path, behave=None, agents=None):
    project = tmp_path / "project"
    (project / ".claude" / "agents").mkdir(parents=True)
    for name, text in (agents or {}).items():
        (project / ".claude" / "agents" / ("%s.md" % name)).write_text(text, encoding="utf-8")
    api = RegistryApi(tmp_path / "steps", project, behave or _behave())
    ctx = RecordingContext({}, project)
    register(ctx, make_host=lambda cwd: HermesAgentHost(api=api.factory, cwd=cwd))
    return api, ctx, Surface(ctx), project


def _run(ctx, args, session="s1"):
    reply = json.loads(ctx.call_tool("workflow", {"script": SCRIPT.read_text(encoding="utf-8"), "args": args},
                                     session=session))
    if reply["status"] != "done":
        return reply, None
    result = Path(os.environ["HERMES_HOME"]) / "workflows" / "runs" / reply["run_id"] / "result.json"
    return reply, json.loads(result.read_text(encoding="utf-8"))["value"]


@pytest.fixture
def script():
    if not SCRIPT.is_file():
        pytest.skip("the skill's mb-team-track.js is not next to this repo")
    return SCRIPT


@pytest.fixture(autouse=True)
def no_runner_left():
    yield
    reap_runners()


def test_the_real_script_runs_executor_verifier_judge_and_ends_with_the_judge_verdict(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    reply, value = _run(ctx, _args(project))

    assert reply["status"] == "done", reply
    assert value[0]["decision"] == "GO" and value[0]["commit_paths"] == ["a.py"]
    order = ["executor of", "plan-verifier for", "final judge"]
    assert [next(m for m in order if m in c["prompt"]) for c in api.calls] == order


def test_mb_role_names_the_registry_lacks_resolve_to_builtin_types(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    _run(ctx, _args(project))

    assert [c["agent_type"] for c in api.calls] == ["general-purpose", "verifier", "verifier"]


def test_a_role_the_registry_defines_keeps_its_own_definition(tmp_path, script):
    agent = "---\nname: mb-judge\ndescription: the project's judge\n---\nJudge.\n"
    api, ctx, surface, project = _setup(tmp_path, agents={"mb-judge": agent})
    surface.user_turn(ASKED)

    _run(ctx, _args(project))

    assert [c["agent_type"] for c in api.calls][-1] == "mb-judge"


def test_a_refused_definition_is_never_replaced_by_a_broader_builtin(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path, agents={"mb-backend": "no frontmatter here\n"})
    surface.user_turn(ASKED)

    _run(ctx, _args(project))

    assert [c["agent_type"] for c in api.calls][0] == "mb-backend"


def test_a_run_needs_the_explicit_request_and_the_script_name_is_one(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)

    surface.user_turn("what is the capital of France?")
    refused, _ = _run(ctx, _args(project))
    surface.user_turn("please run mb-team-track.js now")
    allowed, _ = _run(ctx, _args(project))

    assert refused["status"] == "refused" and allowed["status"] == "done"
    assert len(api.calls) == 3


def test_a_missing_review_cli_refuses_naming_the_program_and_the_reason(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)
    command = "perl -e 'alarm 9; exec @ARGV' no-such-reviewer-cli exec - < {prompt} > {out}"

    reply, _ = _run(ctx, _args(project, rounds=1, command=command))

    assert reply["status"] == "failed" and "no-such-reviewer-cli is not installed" in reply["text"]
    assert "alarm" not in reply["text"] and api.calls == []


def test_a_track_without_review_rounds_needs_no_review_cli(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    reply, value = _run(ctx, _args(project, rounds=0, command="no-such-reviewer-cli {prompt} {out}"))

    assert reply["status"] == "done" and value[0]["reviews"] == []


@pytest.mark.parametrize("start", ["judge", "fix"])
def test_a_start_that_never_runs_the_reviewer_needs_no_review_cli(tmp_path, script, start):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    reply, value = _run(ctx, _args(project, rounds=1, command="no-such-reviewer-cli {prompt}", start=start))

    assert reply["status"] == "done" and api.calls
    assert not [c for c in api.calls if "cross-model review" in c["prompt"]]


@pytest.mark.parametrize("start", ["execute", "verify", "fix-review"])
def test_a_start_that_runs_the_reviewer_refuses_without_its_cli(tmp_path, script, start):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    reply, _ = _run(ctx, _args(project, rounds=1, command="no-such-reviewer-cli {prompt}", start=start))

    assert reply["status"] == "failed" and "no-such-reviewer-cli" in reply["text"] and api.calls == []


def test_a_wrapper_in_front_of_the_missing_cli_does_not_hide_it(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    reply, _ = _run(ctx, _args(project, rounds=1, command="env X=1 no-such-reviewer-cli {prompt} {out}"))

    assert reply["status"] == "failed" and "no-such-reviewer-cli is not installed" in reply["text"]
    assert api.calls == []


def test_a_wrapper_whose_program_cannot_be_told_is_refused_not_trusted(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    reply, _ = _run(ctx, _args(project, rounds=1, command="timeout 600 codex exec - < {prompt} > {out}"))

    assert reply["status"] == "failed" and "timeout" in reply["text"] and api.calls == []


def test_the_refusal_does_not_repeat_argument_values_to_the_model(tmp_path, script):
    api, ctx, surface, project = _setup(tmp_path)
    surface.user_turn(ASKED)

    reply, _ = _run(ctx, _args(project, rounds=1, command="no-such-reviewer-cli --token=SECRET-VALUE {prompt}"))

    assert reply["status"] == "failed" and "SECRET-VALUE" not in reply["text"] and "--token" not in reply["text"]


def test_a_direct_engine_run_of_the_team_script_gets_the_same_review_refusal(tmp_path, script):
    api = FakeApi(tmp_path / "steps")
    host = HermesAgentHost(api=api.factory, cwd=str(tmp_path))

    summary = WorkflowEngine(host=host).run(SCRIPT.read_text(encoding="utf-8"),
                                            args=_args(tmp_path, rounds=1, command="no-such-reviewer-cli {prompt}"))

    assert summary.status == "failed" and "no-such-reviewer-cli is not installed" in summary.text
    assert api.calls == []


def test_another_script_with_tracks_and_review_args_is_not_preflighted(tmp_path):
    api = FakeApi(tmp_path / "steps")
    host = HermesAgentHost(api=api.factory, cwd=str(tmp_path))
    args = {"review": {"command": "no-such-reviewer-cli"}, "tracks": [{"id": "T1", "review_rounds": 1}]}

    summary = WorkflowEngine(host=host).run(
        "export const meta = { name: 'other', description: 'x' }\nreturn args.tracks.length", args=args)

    assert summary.status == "done", summary.text


@pytest.mark.parametrize("verdict", ["APPROVED", "SKIPPED: codex is not authenticated"])
def test_the_review_command_runs_and_its_verdict_comes_from_the_file_it_wrote(tmp_path, script, verdict):
    api, ctx, surface, project = _setup(tmp_path)
    api.behave = _reviewer(project, verdict)
    surface.user_turn(ASKED)

    reply, value = _run(ctx, _args(project, rounds=1))

    wrapper = [c for c in api.calls if "cross-model review" in c["prompt"]][0]
    assert wrapper["agent_type"] == "verifier"
    assert value[0]["reviews"] == [verdict] and value[0]["decision"] == "GO"


def test_a_script_copy_in_the_workspace_loads_and_passes_the_prescan(tmp_path, script):
    (tmp_path / "copy.js").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    api = FakeApi(tmp_path / "steps")
    host = HermesAgentHost(api=api.factory, cwd=str(tmp_path))

    loaded = host.load({"scriptPath": "copy.js"})
    outside = host.load({"scriptPath": str(SCRIPT)})
    summary = WorkflowEngine(host=host).run(loaded["script"], args={"script_sha": "stale", "tracks": [{"id": "T1"}]})

    assert loaded["ok"] is True and outside["ok"] is False and "outside the session workspace" in outside["message"]
    assert summary.status == "done", summary.text
    assert "STALE_SCRIPT" in summary.text and api.calls == []
