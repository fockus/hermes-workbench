"""Wiring and safe degradation (Task 16; REQ-001, REQ-026): `register(ctx)` hands Hermes the harness_*
tools and `hermes harness doctor`, the package exports the step API, and at start each harness's CLI is
checked against its profile — one that lost a flag it relies on is disabled with a warning while the
others keep working; a missing flag with a documented fallback degrades to it. A broken build or changed
seams register nothing; an error from a seam once registration began reaches Hermes' rollback."""

import argparse
import contextlib
import io
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

import pytest
from hr_fakes import FIXTURES
from hr_steps import make_spec

import harnessrunner
from harnessrunner import _yaml as yaml
from harnessrunner import adapters, tools

MANIFEST = yaml.safe_load((Path(harnessrunner.__file__).parent / "plugin.yaml").read_text())
TOOL_NAMES = ["harness_list", "harness_read", "harness_send", "harness_stop", "harness_resume"]
LOST_FLAGS = {"codex": "Usage: codex\n", "codex_exec": "Usage: codex exec\n",
              "codex_exec_resume": "Usage: codex exec resume\n"}
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


class FakeContext:
    """Hermes' PluginContext seams the plugin uses (hermes_cli/plugins_context.py signatures)."""

    def __init__(self):
        self.tools, self.cli = {}, {}

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_cli_command(self, name, help, setup_fn, handler_fn=None, description=""):
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}


def run_cli(ctx: FakeContext, argv: list[str]) -> tuple[str, int]:
    parser = argparse.ArgumentParser(prog="hermes harness")
    ctx.cli["harness"]["setup_fn"](parser)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = ctx.cli["harness"]["handler_fn"](parser.parse_args(argv))
    return out.getvalue(), code


def join_start_checks(timeout: float = 30) -> None:
    for thread in threading.enumerate():
        if thread.name.startswith("harness-runner-check"):
            thread.join(timeout)


def warnings_of(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_register_adds_the_five_harness_tools_and_the_doctor_command(fake_bin):
    fake_bin.install("claude")
    fake_bin.install("codex")
    ctx = FakeContext()

    harnessrunner.register(ctx)

    assert list(ctx.tools) == TOOL_NAMES == MANIFEST["provides_tools"]
    assert all(t["toolset"] == tools.TOOLSET and t["schema"]["name"] == n for n, t in ctx.tools.items())
    assert json.loads(ctx.tools["harness_list"]["handler"]({})) == []
    output, code = run_cli(ctx, ["doctor"])
    assert "claude-code: ok" in output and "codex: ok" in output and code == 1  # pi is not installed here


def test_package_exports_the_step_api_for_its_callers():
    assert harnessrunner.Runner().run_step  # the facade, importable from the package root
    assert isinstance(harnessrunner.Runner(), harnessrunner.HarnessRunner)
    assert {"Runner", "StepSpec", "StepResult", "HarnessRunner", "register"} <= set(harnessrunner.__all__)


def test_codex_without_a_required_flag_is_disabled_with_a_warning_and_claude_still_runs(tmp_path, fake_bin, caplog):
    fake_bin.install("claude")
    fake_bin.install("codex", help=LOST_FLAGS)
    caplog.set_level(logging.WARNING)

    harnessrunner.register(FakeContext())
    join_start_checks()  # register only starts them
    started = warnings_of(caplog)
    runner = harnessrunner.Runner()
    codex = runner.run_step(make_spec(tmp_path, task_id="t-codex", harness="codex"))
    ok = runner.run_step(make_spec(tmp_path, task_id="t-claude"))

    assert any(w.startswith("codex disabled") for w in started)  # warned at start, before any step
    assert fake_bin.runs("codex") == [] and codex.exit_status != 0 and "codex" in codex.reply
    assert ok.exit_status == 0 and ok.reply == "OK" and len(fake_bin.runs("claude")) == 1


def test_an_updated_cli_is_checked_again_and_runs(tmp_path, fake_bin):
    fake_bin.install("codex", help=LOST_FLAGS)
    harnessrunner.register(FakeContext())
    runner = harnessrunner.Runner()
    assert runner.run_step(make_spec(tmp_path, task_id="t-old", harness="codex")).exit_status != 0

    fake_bin.install("codex")  # the CLI was updated while Hermes runs

    assert runner.run_step(make_spec(tmp_path, task_id="t-new", harness="codex")).exit_status == 0
    assert len(fake_bin.runs("codex")) == 1


def test_a_lost_flag_with_a_documented_fallback_degrades_to_it(tmp_path, fake_bin, caplog):
    page = (FIXTURES / "help" / "claude.txt").read_text()
    fake_bin.install("claude", help={"claude": page.replace("--json-schema", "").replace("--effort", "")},
                     stream="schema")
    caplog.set_level(logging.WARNING)

    harnessrunner.register(FakeContext())
    result = harnessrunner.Runner().run_step(make_spec(tmp_path, effort="high", output_schema=SCHEMA))

    argv = fake_bin.runs("claude")[0]["argv"]
    assert "--json-schema" not in argv and "--effort" not in argv
    assert result.exit_status == 0 and result.effort is None
    claude_warnings = [w for w in warnings_of(caplog) if w.startswith("claude-code")]
    assert sum("json_schema falls back to prompt" in w for w in claude_warnings) == 1
    assert sum("effort falls back to harness-default" in w for w in claude_warnings) == 1


def test_an_absent_cli_is_disabled_with_a_warning(tmp_path, fake_bin, caplog):
    fake_bin.install("claude")
    caplog.set_level(logging.WARNING)

    harnessrunner.register(FakeContext())
    join_start_checks()
    started = [w for w in warnings_of(caplog) if w.startswith("codex")]
    codex = harnessrunner.Runner().run_step(make_spec(tmp_path, task_id="t-codex", harness="codex"))

    assert started == ["codex disabled: `codex` is not installed"]  # one warning at start, not one per flag
    assert codex.exit_status != 0 and "not installed" in codex.reply


class OtherContext:
    """A PluginContext whose seams changed shape."""

    def __init__(self):
        self.calls = []

    def register_tool(self, spec):
        self.calls.append(spec)

    def register_cli_command(self, spec):
        self.calls.append(spec)


@pytest.mark.parametrize("ctx", [OtherContext(), object()], ids=["changed-seams", "no-seams"])
def test_register_with_mismatched_seams_registers_nothing_and_warns_once(ctx, caplog):
    caplog.set_level(logging.WARNING)

    harnessrunner.register(ctx)

    assert getattr(ctx, "calls", []) == []
    assert len(warnings_of(caplog)) == 1 and "harness-runner" in warnings_of(caplog)[0]


def test_register_with_a_build_error_registers_nothing_and_warns_once(monkeypatch, caplog):
    monkeypatch.delattr(harnessrunner, "tools")
    monkeypatch.setitem(sys.modules, "harnessrunner.tools", None)  # importing the tools module now fails
    caplog.set_level(logging.WARNING)
    ctx = FakeContext()

    harnessrunner.register(ctx)

    assert ctx.tools == {} and ctx.cli == {}
    assert len(warnings_of(caplog)) == 1 and "harness-runner" in warnings_of(caplog)[0]



def test_register_returns_fast_while_a_cli_hangs_on_help_and_only_that_harness_waits(tmp_path, fake_bin):
    # Hermes gives import + register() 10 s (plugins.load_timeout_seconds); a hung `claude --help` must not
    # hold register, nor the steps of another harness.
    fake_bin.install("codex")
    pidfile = tmp_path / "hung.pid"
    (fake_bin.dir / "claude").write_text("#!/bin/sh\necho $$ > %s\nexec /bin/sleep 12\n" % pidfile)
    (fake_bin.dir / "claude").chmod(0o755)
    ctx = FakeContext()
    try:
        started = time.monotonic()
        harnessrunner.register(ctx)
        took = time.monotonic() - started
        codex = harnessrunner.Runner().run_step(make_spec(tmp_path, task_id="t-codex", harness="codex"))
        codex_took = time.monotonic() - started

        assert took < 5 and list(ctx.tools) == TOOL_NAMES and "harness" in ctx.cli
        assert codex.exit_status == 0 and codex_took < 9  # claude's check is still hanging
    finally:
        if pidfile.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
        for thread in threading.enumerate():
            if thread.name.startswith("harness-runner-check"):
                thread.join(10)


def test_a_step_for_a_harness_without_an_adapter_fails_with_a_reason_instead_of_raising(tmp_path, fake_bin,
                                                                                      monkeypatch):
    fake_bin.install("pi")
    monkeypatch.delitem(adapters.MODULES, "pi")  # every harness has one since Task 14: a build that lost one

    result = harnessrunner.Runner().run_step(make_spec(tmp_path, task_id="t-pi", harness="pi", model="kimi"))

    assert result.exit_status != 0 and "pi" in result.reply and "adapter" in result.reply
    assert fake_bin.runs("pi") == []


class RejectingContext(FakeContext):
    """Accepts the first tool, then refuses one (a name clash): Hermes rolls back what was registered."""

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        if self.tools:
            raise RuntimeError("tool %s clashes with a registered one" % name)
        super().register_tool(name, toolset, schema, handler)


def test_a_seam_that_fails_after_registration_began_reaches_hermes_rollback(fake_bin):
    ctx = RejectingContext()

    with pytest.raises(RuntimeError, match="clashes"):
        harnessrunner.register(ctx)

    assert list(ctx.tools) == TOOL_NAMES[:1]


def test_the_start_time_check_runs_in_the_hermes_profile_that_registered_the_plugin(tmp_path, fake_bin, caplog):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    profile_home = tmp_path / "profile-home"
    (profile_home / "harness").mkdir(parents=True)
    (profile_home / "harness" / "claude-code.yaml").write_text("binary: claude-profile-only\n")
    caplog.set_level(logging.WARNING)
    token = set_hermes_home_override(profile_home)
    try:
        harnessrunner.register(FakeContext())
    finally:
        reset_hermes_home_override(token)
    join_start_checks()

    assert any("claude-profile-only" in message for message in warnings_of(caplog))
