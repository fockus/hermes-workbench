"""Agent API harness agents (REQ-032): codex-/pi- agents run through a fake HarnessRunner, never
delegate_task; workspace, read-only mode, step files, secrets and failures."""

import sys
import types

import pytest
import sa_api_fakes
from sa_api_fakes import fake_harness, SCHEMA
from sa_fakes import FakeDelegateRunner

# the shared fixtures, bound in this module so pytest finds them (autouse ones apply to every test here)
fresh_process = sa_api_fakes.fresh_process
registry = sa_api_fakes.registry
workspace = sa_api_fakes.workspace


def test_codex_prefixed_agent_runs_in_the_harness_runner_not_delegate_task(registry, monkeypatch):
    from subagents.api import SubagentsAPI

    stock = FakeDelegateRunner(monkeypatch)
    steps = fake_harness(monkeypatch)
    result = SubagentsAPI(registry=registry).spawn("codexer", "port the parser", root_task="wf")
    (step,) = steps
    assert (step.harness, step.model, step.effort) == ("codex", "gpt-5.6-sol", "high")
    assert step.prompt == "CODEX\n\nport the parser"  # a user definition's body leads the prompt
    assert result.status == "done" and "ported" in result.line and result.subagent_id == "hs-1"
    assert not stock.calls


def test_codex_prefixed_agent_fails_explicitly_without_harness_runner(registry, monkeypatch):
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    stock = FakeDelegateRunner(monkeypatch)
    monkeypatch.setitem(sys.modules, "harnessrunner", None)
    api = SubagentsAPI(registry=registry)
    result = api.spawn("general-purpose", "port it", model="codex:gpt-5.6-sol")
    assert result.status == "failed" and "harness-runner not installed" in result.line
    assert not stock.calls and api.status()[0]["status"] == "failed"
    assert get_limiter().preview(None) == "running" and not get_limiter()._running  # no slot left behind


def test_harness_step_runs_in_the_session_workspace_never_the_process_cwd(registry, monkeypatch, tmp_path,
                                                                          workspace):
    from subagents.api import SubagentsAPI

    monkeypatch.chdir(tmp_path)  # the gateway process's own cwd
    steps = fake_harness(monkeypatch)
    SubagentsAPI(registry=registry).spawn("codexer", "port it")
    assert (steps[0].cwd, steps[0].mb_path) == (workspace, workspace / ".memory-bank")
    result = SubagentsAPI(registry=registry, cwd=lambda: "").spawn("codexer", "port it")
    assert result.status == "failed" and "no workspace" in result.line and len(steps) == 1


def test_a_harness_agent_with_bash_but_no_write_tools_runs_read_only(registry, monkeypatch):
    from subagents.api import SubagentsAPI

    steps = fake_harness(monkeypatch)
    SubagentsAPI(registry=registry).spawn("checker", "review the diff")
    assert steps[0].read_only is True


def test_a_harness_reviewer_without_a_tools_field_but_no_write_edit_runs_read_only(registry, monkeypatch,
                                                                                  isolated_home):
    from subagents.api import SubagentsAPI

    (isolated_home / "agents" / "reviewer.md").write_text(
        "---\nname: reviewer\ndescription: reviews\ndisallowedTools: Write, Edit\nmodel: codex:gpt-5.6-sol\n---\nR\n",
        encoding="utf-8")
    steps = fake_harness(monkeypatch)
    SubagentsAPI(registry=registry).spawn("reviewer", "review the diff")
    assert steps[0].read_only is True


def test_a_user_harness_agent_keeps_its_own_definition(registry, monkeypatch, isolated_home):
    import harnessrunner.mb as mb

    from subagents.api import SubagentsAPI

    steps = fake_harness(monkeypatch)
    monkeypatch.setitem(sys.modules, "harnessrunner.mb", mb)
    monkeypatch.setenv("MB_SKILLS_ROOT", str(registry.skills_root))
    SubagentsAPI(registry=registry).spawn("codexer", "port it")
    assert steps[0].agent_type is None and steps[0].prompt.startswith("CODEX") and "port it" in steps[0].prompt
    monkeypatch.setenv("MB_SKILLS_ROOT", str(isolated_home))  # the definition is the Memory Bank skill's own
    SubagentsAPI(registry=registry).spawn("codexer", "port it")
    assert (steps[1].agent_type, steps[1].prompt) == ("codexer", "port it")


def test_a_schema_violation_is_failed_on_both_routes(registry, monkeypatch):
    from subagents.api import SubagentsAPI

    FakeDelegateRunner(monkeypatch, {"results": [{"status": "completed", "summary": "{}", "schema_valid": False,
                                                  "schema_errors": ["ok is a required property"]}]})
    api = SubagentsAPI(registry=registry)
    stock = api.spawn("reader", "check it", schema=SCHEMA)
    fake_harness(monkeypatch, reply="{}", schema_errors=("ok is a required property",))
    harness = api.spawn("codexer", "port it", schema=SCHEMA)
    for result in (stock, harness):
        assert result.status == "failed" and "ok is a required property" in result.line


def test_the_full_result_and_structured_reply_are_kept_in_a_step_file(registry, monkeypatch):
    from subagents.api import SubagentsAPI

    answer = "finding " * 60
    FakeDelegateRunner(monkeypatch, {"results": [{"status": "completed", "summary": answer, "subagent_id": "sa-1"}]})
    api = SubagentsAPI(registry=registry)
    stock = api.spawn("reader", "check it")
    fake_harness(monkeypatch, reply="done", structured={"ok": True, "notes": "x" * 300})
    harness = api.spawn("codexer", "port it", schema=SCHEMA)
    for result, expected in ((stock, answer.strip()), (harness, '"notes": "' + "x" * 300)):
        text = result.step_file.read_text(encoding="utf-8")
        assert text.startswith("## Summary") and expected in text
        assert result.step_file.stat().st_mode & 0o777 == 0o600
        assert api.status()[[stock, harness].index(result)]["step_file"] == result.step_file


def test_harness_secrets_never_reach_the_step_file_line_or_log(registry, monkeypatch, caplog):
    from subagents.api import SubagentsAPI

    token = "sk-abcdefghijklmnopqrstuvwxyz123456"
    fake_harness(monkeypatch, reply="leaked %s" % token, structured={"DB_PASSWORD": "hunter2value"},
                  schema_errors=("ok is a required property",))
    result = SubagentsAPI(registry=registry).spawn("codexer", "port it", schema=SCHEMA)
    text = result.step_file.read_text(encoding="utf-8")
    assert result.status == "failed" and "DB_PASSWORD" in text
    for secret in ("hunter2value", token):
        assert secret not in text and secret not in result.line and secret not in caplog.text


def test_a_background_harness_failure_is_not_overwritten_by_running(registry, monkeypatch):
    import subagents.api as api_module

    class Inline:
        def __init__(self, target, args, **_):
            self.run = lambda: target(*args)

        def start(self):
            self.run()

    class Broken:
        def run_step(self, step):
            raise RuntimeError("codex crashed")

    monkeypatch.setitem(sys.modules, "harnessrunner", types.SimpleNamespace(Runner=Broken))
    monkeypatch.setattr(api_module.threading, "Thread", Inline)
    api = api_module.SubagentsAPI(registry=registry)
    assert api.spawn("codexer", "port it", background=True).status == "running"
    assert api.status()[0]["status"] == "failed"


@pytest.mark.parametrize("background", [False, True])
def test_an_unwritable_step_file_fails_the_run(registry, monkeypatch, background):
    import subagents.api as api_module

    class Inline:
        def __init__(self, target, args, **_):
            self.run = lambda: target(*args)

        def start(self):
            self.run()

    def full_disk(*_):
        raise OSError(28, "No space left on device")

    fake_harness(monkeypatch)
    monkeypatch.setattr(api_module, "_step_file", full_disk)
    monkeypatch.setattr(api_module.threading, "Thread", Inline)
    api = api_module.SubagentsAPI(registry=registry)
    result = api.spawn("codexer", "port it", background=background)
    assert api.status()[0]["status"] == "failed" and "step file not written" in api.status()[0]["line"]
    assert background or result.status == "failed"


@pytest.mark.parametrize(
    ("enabled", "source", "present", "expected_manager"),
    [
        (True, "user", True, True),
        (False, "user", True, False),
        (True, "project", True, False),
        (True, "user", False, False),
    ],
    ids=[
        "enabled-user-allowed",
        "disabled-user-refused",
        "project-source-refused",
        "absent-manager-entry-refused",
    ],
)
def test_runner_class_uses_only_enabled_trusted_manager_module(
        monkeypatch, enabled, source, present, expected_manager):
    from subagents import api_step
    import hermes_cli.plugins as plugins

    foreign_runner = type("ForeignRunner", (), {})
    manager_runner = type("ManagerRunner", (), {})
    manager_module = types.SimpleNamespace(Runner=manager_runner)
    entries = {}
    if present:
        entries["harness-runner"] = types.SimpleNamespace(
            enabled=enabled,
            module=manager_module,
            manifest=types.SimpleNamespace(name="harness-runner", source=source),
        )
    manager = types.SimpleNamespace(_plugins=entries)
    monkeypatch.setitem(sys.modules, "harnessrunner", types.SimpleNamespace(Runner=foreign_runner))
    monkeypatch.setattr(plugins, "get_plugin_manager", lambda: manager)
    monkeypatch.setattr(api_step, "__package__", "hermes_plugins.subagents__home_b")
    found = api_step.runner_class()
    assert found is (manager_runner if expected_manager else None)
