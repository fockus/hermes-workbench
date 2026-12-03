"""Unit tests of the workflow-engine contract checks: each one ACCEPTS the conforming reference plugin
and REJECTS the reference that violates exactly its requirement; the registry in tasks.md runs them."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import asyncio
import subprocess
from types import SimpleNamespace

import pytest
import wf_checks_agents
import wf_checks_controls
import wf_checks_entry
import wf_checks_limits
import wf_checks_runner
import wf_checks_store
from wf_contract_harness import RecordingContext, Surface, make_env, product_loader
from wf_contract_reference import reference_loader
from wf_contract_run import reap_runners

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SPEC = REPO / ".memory-bank" / "specs" / "workflow-engine"
CHECKS = sorted(
    ((getattr(mod, name), "REQ-%s" % name.rsplit("_", 1)[1])
     for mod in (wf_checks_runner, wf_checks_entry, wf_checks_agents, wf_checks_store, wf_checks_limits,
                 wf_checks_controls)
     for name in dir(mod) if name.startswith("check_req_")),
    key=lambda pair: pair[1],
)
IDS = [req for _, req in CHECKS]
# A stock Hermes child (subagents.api -> delegate_task) is never handed a cwd, so no conforming
# reference can run it in a worktree yet: HANDOVER extract:per-spawn workspace for Hermes children.
NO_HERMES_CWD = pytest.mark.xfail(raises=AssertionError, strict=True,
                                  reason="SubagentsAPI.spawn gives a Hermes child no cwd (HANDOVER)")
ACCEPTED = [pytest.param(check, req, marks=NO_HERMES_CWD) if req == "REQ-027" else (check, req)
            for check, req in CHECKS]


@pytest.fixture(autouse=True)
def _reap():
    yield
    reap_runners()


def _registry() -> list[dict]:
    text = (SPEC / "tasks.md").read_text(encoding="utf-8")
    block = re.search(r"```json Contract-checkers\n(.*?)\n```", text, re.S)
    assert block, "tasks.md Task 1 has no Contract-checkers registry"
    return json.loads(block.group(1))["checkers"]


@pytest.mark.skipif(not SPEC.is_dir(), reason="the specs live in the private Memory Bank")
def test_checks_cover_every_gated_requirement_once():
    text = (SPEC / "requirements.md").read_text(encoding="utf-8")
    gated = sorted(set(re.findall(r"^- \*\*(REQ-\d{3})\*\*", text, re.M)))
    assert len(gated) == 37 and IDS == gated


@pytest.mark.skipif(not SPEC.is_dir(), reason="the specs live in the private Memory Bank")
def test_registry_runs_each_check_through_its_own_test():
    rows = _registry()
    assert sorted(r["covers"][0] for r in rows) == IDS
    for row in rows:
        req = row["covers"][0]
        assert row["output_ere"] == "%s violated: " % req
        assert row["evidence"] == "tmp/contract-gate/workflow-engine/%s.{phase}.json" % row["id"]
        assert row["argv"] == ["bash", "scripts/hermes-pytest.sh", "-q", "-p", "no:cacheprovider", row["path"],
                               "-k", "test_" + row["id"]]
        tree = ast.parse((REPO / row["path"]).read_text(encoding="utf-8"))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "test_" + row["id"])
        code = ast.unparse(fn)
        assert ".check_req_%s, '%s'," % (req[4:], req) in code


@pytest.mark.parametrize(("check", "req"), ACCEPTED, ids=IDS)
def test_check_conforming_reference_accepted(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    check(reference_loader(env, set()), env, monkeypatch)


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_reference_violating_its_requirement_rejected(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^%s violated: " % req):
        check(reference_loader(env, {req}), env, monkeypatch)


def test_product_loader_absent_plugin_reports_declared_red(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^REQ-013 violated: the workflows plugin is not loadable"):
        product_loader(env, "REQ-013", root=tmp_path)()


def test_product_loader_foreign_package_first_on_path_never_runs(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    (tmp_path / "product" / "workflows").mkdir(parents=True)
    (tmp_path / "product" / "workflows" / "__init__.py").write_text("", encoding="utf-8")
    marker = tmp_path / "foreign-ran"
    (tmp_path / "foreign" / "workflows").mkdir(parents=True)
    (tmp_path / "foreign" / "workflows" / "__init__.py").write_text(
        "open(%r, 'w').close()\n" % str(marker), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path / "foreign"))
    with pytest.raises(AssertionError, match=r"^REQ-013 violated: the workflows plugin is not loadable from"):
        product_loader(env, "REQ-013", root=tmp_path / "product")()
    assert not marker.exists()


def test_recording_context_dispatches_like_hermes_narrowed_and_awaited():
    ctx = RecordingContext()
    ctx.register_tool("plain", "t", {}, lambda args: "plain %s" % args["x"])

    async def async_tool(args, session_id=None):
        await asyncio.sleep(0)
        return {"session": session_id}

    async def async_command(raw):
        return "cmd %s" % raw

    ctx.register_tool("async", "t", {}, async_tool)
    ctx.register_command("c", async_command)
    assert ctx.call_tool("plain", {"x": 1}) == "plain 1"
    assert json.loads(ctx.call_tool("async", {}, session="s9")) == {"session": "s9"}
    assert Surface(ctx).command("REQ-025", "c", "go") == "cmd go"


class _RespawningEngine:
    """Never idle-stops and starts a new runner each time one is killed, up to ``lives`` times."""

    def __init__(self, runner: Path, lives: int = 5) -> None:
        self.runner, self.lives = runner, lives

    def run(self, source, **_kw):
        for _ in range(self.lives):
            subprocess.run(["node", str(self.runner)], check=False)
        return SimpleNamespace(status="failed", text="runner kept dying", run_id="x")


def test_check_req_031_failing_leaves_no_runner_behind(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    runner = tmp_path / "respawn" / "main.mjs"
    runner.parent.mkdir()
    runner.write_text("while (true) {}\n", encoding="utf-8")
    engine = _RespawningEngine(runner)
    plugin = type("P", (), {"engine": lambda self, host: engine})()
    with pytest.raises(AssertionError, match=r"^REQ-031 violated: "):
        wf_checks_limits.check_req_031(lambda: plugin, env, monkeypatch)
    out = subprocess.run(["ps", "-A", "-o", "command="], capture_output=True, text=True).stdout
    assert str(runner) not in out
