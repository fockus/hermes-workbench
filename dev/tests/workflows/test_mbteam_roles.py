"""mb-team-track.js on Hermes without the script: role type resolution, the opt-in phrase and the review preflight
(MBT-HERMESWF). Needs no skill checkout."""

import importlib.util
import sys

import pytest

from workflows.mbteam_roles import resolve, review_refusal, run_refusal
from workflows.optin import opts_in


def _foreign_registry(monkeypatch, project, folder):
    """The project's registry loaded the way Hermes loads a plugin: under another module name, so its exception
    classes are not the ones ``import subagents.registry`` would give; that import is not available."""
    import subagents.registry as real

    name = "hermes_plugins.subagents.registry"
    spec = importlib.util.spec_from_file_location(name, real.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setitem(sys.modules, "subagents.registry", None)
    return type("Api", (), {"registry": module.Registry(project, hermes_home=folder / "hh", home=folder / "home",
                                                        skills_root=folder / "sk")})()


@pytest.mark.parametrize("command", ["", "   ", "perl -e 'alarm 9", "perl -e 'x'", None])
def test_a_review_command_that_names_no_program_is_refused(command):
    args = {"review": {"command": command}, "tracks": [{"id": "T1", "review_rounds": 1}]}

    reason = review_refusal(args, lambda probe: {"ok": True})

    assert reason and "names no program" in reason and "alarm" not in reason


def test_a_role_outside_the_pipeline_keeps_its_name():
    assert resolve("my-own-agent", object()) == "my-own-agent"


@pytest.mark.parametrize("role", ["codex-reviewer", "mb-researcher", "mb-judge", "plan-verifier"])
def test_roles_the_skill_denies_write_and_edit_get_the_read_only_builtin(role):
    assert resolve(role, _unknown_registry()) == "verifier"


def _unknown_registry():
    from subagents.registry import UnknownAgentType

    def find(name):
        raise UnknownAgentType(name, [])
    return type("Api", (), {"registry": type("Reg", (), {"find": staticmethod(find)})()})()


def test_an_unknown_type_resolves_and_a_refused_one_is_kept_under_the_plugin_namespace(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".claude" / "agents").mkdir(parents=True)
    (project / ".claude" / "agents" / "mb-backend.md").write_text("no frontmatter here\n", encoding="utf-8")
    api = _foreign_registry(monkeypatch, project, tmp_path)

    assert resolve("mb-judge", api) == "verifier"
    assert resolve("mb-backend", api) == "mb-backend"


@pytest.mark.parametrize("text", ["run mb-team-track for track T1", "please run mb-team-track.js now",
                                  "Launch mb-team-track.", "запусти workflow mb-team-track"])
def test_an_explicit_run_request_of_the_script_opts_in(text):
    assert opts_in(text)


@pytest.mark.parametrize("text", ["do not run mb-team-track", "don't run mb-team-track.js",
                                  "what does mb-team-track.js do?", "run mb-team-tracker", "see mb-team-track"])
def test_a_mention_of_the_script_is_not_a_request_to_run_it(text):
    assert not opts_in(text)



@pytest.mark.parametrize("source", ["export const meta = { name: 'other' }", "", None, 42])
def test_a_script_that_is_not_the_team_script_is_never_preflighted(source):
    args = {"review": {"command": "no-such-reviewer-cli"}, "tracks": [{"id": "T1", "review_rounds": 1}]}

    assert run_refusal(source, args, lambda probe: {"ok": False}) is None
