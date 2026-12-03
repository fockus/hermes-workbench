"""Shared pieces of the harness-runner integration and e2e scenarios: the plugin registered on a recording
PluginContext stand-in (used the way Hermes uses it), profile layers in the temporary HERMES_HOME, the step's
kanban comments and a restarted Hermes, played by a parent process that dies mid-step."""

import argparse
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from hermes_cli import kanban_db

import harnessrunner

PI_DEEPSEEK = "paid_api_allowlist: [deepseek]\n"
DEEPSEEK = "deepseek/deepseek-chat"
UC_AUTHOR = "harness-runner:uc"
PARENT = """
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
from pathlib import Path
from hr_steps import make_spec
from harnessrunner.api import Runner
Runner().run_step(make_spec(Path(sys.argv[2]), **json.loads(sys.argv[3])))
"""


class Plugin:
    """What `register(ctx)` hands to Hermes' PluginContext, used the way Hermes uses it."""

    def __init__(self):
        self.tools, self.cli = {}, {}
        harnessrunner.register(self)

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        self.tools[name] = handler

    def register_cli_command(self, name, help, setup_fn, handler_fn=None, description=""):
        self.cli[name] = (setup_fn, handler_fn)

    def tool(self, name: str, **args):
        return json.loads(self.tools[name](args))

    def hermes(self, *argv: str) -> tuple[list[str], int]:
        setup, handler = self.cli[argv[0]]
        parser = argparse.ArgumentParser(prog="hermes " + argv[0])
        setup(parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = handler(parser.parse_args(list(argv[1:])))
        return out.getvalue().splitlines(), code

    def states(self) -> dict[str, str]:
        return {step["task_id"]: step["state"] for step in self.tool("harness_list")}


def layer(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def user_layer(harness: str, text: str) -> None:
    layer(Path(os.environ["HERMES_HOME"]) / "harness" / (harness + ".yaml"), text)


def uc_comments(conn, task: str) -> list[str]:
    return [c.body for c in kanban_db.list_comments(conn, task) if c.author == UC_AUTHOR]


def ledger(home: Path) -> list[dict]:
    path = home / ".hermes" / "harness" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Hermes:
    """A Hermes process running one step (`make_spec(tmp_path, **spec)`); `crash` kills it and its own group,
    while the harness it started lives on in a group of its own, like after a real restart."""

    def __init__(self, tmp_path: Path, **spec):
        self.proc = subprocess.Popen([sys.executable, "-I", "-c", PARENT, json.dumps(sys.path), str(tmp_path),
                                      json.dumps(spec)], start_new_session=True)

    def crash(self) -> None:
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc.wait(10)
