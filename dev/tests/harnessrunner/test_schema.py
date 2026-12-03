"""Output schemas (REQ-006): the schema reaches each harness its own way, every answer is validated
with jsonschema, and a miss comes back as schema errors without a second run."""

import json

import pytest
from hr_steps import git_tree, make_spec, opt

from harnessrunner import schema
from harnessrunner.api import Runner

VERDICT = {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"],
           "additionalProperties": False}
WITH_SUMMARY = {**VERDICT, "properties": {**VERDICT["properties"], "summary": {"type": "string"}},
                "required": ["verdict", "summary"]}


def run(fake_bin, tmp_path, harness: str, stream: str, output_schema: dict):
    fake_bin.install({"claude-code": "claude", "codex": "codex"}[harness], runs=[{"stream": stream}])
    return Runner().run_step(make_spec(tmp_path, harness=harness, output_schema=output_schema))


def test_claude_gets_the_schema_as_json_schema_and_a_valid_answer_is_structured(fake_bin, tmp_path):
    result = run(fake_bin, tmp_path, "claude-code", "schema", VERDICT)

    [call] = fake_bin.runs("claude")
    assert json.loads(opt(call["argv"], "--json-schema")) == VERDICT
    assert result.structured == {"verdict": "pass"} and result.schema_errors == () and result.exit_status == 0


def test_codex_gets_the_schema_as_an_output_schema_file_and_a_valid_answer_is_structured(fake_bin, tmp_path):
    result = run(fake_bin, tmp_path, "codex", "schema", VERDICT)

    [call] = fake_bin.runs("codex")
    assert json.loads(open(opt(call["argv"], "--output-schema")).read()) == VERDICT
    assert result.structured == {"verdict": "pass"} and result.schema_errors == ()


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
def test_a_missing_required_field_gives_schema_errors_and_no_second_run(fake_bin, tmp_path, harness):
    result = run(fake_bin, tmp_path, harness, "schema", WITH_SUMMARY)

    assert result.structured is None
    assert any("summary" in error for error in result.schema_errors)
    assert len(fake_bin.runs({"claude-code": "claude", "codex": "codex"}[harness])) == 1


def test_an_answer_that_is_not_json_gives_a_schema_error(fake_bin, tmp_path):
    result = run(fake_bin, tmp_path, "codex", "normal", VERDICT)

    assert result.structured is None and result.schema_errors and "JSON" in result.schema_errors[0]
    assert len(fake_bin.runs("codex")) == 1


def test_a_step_without_a_schema_passes_no_schema_flag(fake_bin, tmp_path):
    result = run(fake_bin, tmp_path, "claude-code", "normal", None)

    assert "--json-schema" not in fake_bin.runs("claude")[0]["argv"]
    assert result.structured is None and result.schema_errors == ()


def test_pi_gets_the_schema_in_the_prompt_and_a_fenced_answer_validates(tmp_path):
    prompt, args = schema.apply("pi", VERDICT, "Review the diff", tmp_path)

    assert args == () and prompt.startswith("Review the diff") and json.dumps(VERDICT, indent=2) in prompt
    assert schema.validate(VERDICT, None, '```json\n{"verdict": "pass"}\n```') == ({"verdict": "pass"}, ())
    structured, errors = schema.validate(VERDICT, None, '{"verdict": 3}')
    assert structured is None and "verdict" in errors[0]


@pytest.mark.parametrize("harness, name", [("claude-code", "claude"), ("codex", "codex")])
def test_a_schema_enabled_reviewer_still_gets_the_changes_in_its_prompt(fake_bin, tmp_path, harness, name):
    tree = git_tree(tmp_path)
    (tree / "README.md").write_text("project\nchanged line\n")
    fake_bin.install(name)

    Runner().run_step(make_spec(tmp_path, harness=harness, role="reviewer", read_only=True, output_schema=VERDICT))

    assert "+changed line" in json.dumps(fake_bin.log(name))
