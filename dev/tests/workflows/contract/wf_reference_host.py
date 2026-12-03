"""Reference plugin (test double): the Hermes agent host (hermes-subagents API, harness-runner,
worktrees, gates, schema retries) and the saved-workflow lookup. Never imported by product code."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HARNESSES = ("claude-code:", "codex:", "pi:")
TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "number": (int, float), "integer": int}


def saved_dirs(root: Path, broken: frozenset) -> list[Path]:
    cwd, hermes = Path.cwd(), Path(os.environ["HERMES_HOME"])
    dirs = [cwd / ".hermes" / "workflows", cwd / ".agents" / "workflows", cwd / ".claude" / "workflows",
            hermes / "workflows", Path.home() / ".claude" / "workflows", root / "templates"]
    return [dirs[3], *dirs[:3], *dirs[4:]] if "REQ-016" in broken else dirs


def find_saved(name: str, root: Path, broken: frozenset) -> Path | None:
    return next((d / ("%s.js" % name) for d in saved_dirs(root, broken) if (d / ("%s.js" % name)).is_file()), None)


def saved_names(root: Path, broken: frozenset) -> list[str]:
    return sorted({p.stem for d in saved_dirs(root, broken) if d.is_dir() for p in d.glob("*.js")})


def schema_error(value: Any, schema: dict, path: str = "$") -> str | None:
    kind = schema.get("type")
    if kind in TYPES and (not isinstance(value, TYPES[kind]) or (kind != "boolean" and isinstance(value, bool))):
        return "%s is not %s" % (path, kind)
    if "enum" in schema and value not in schema["enum"]:
        return "%s is not one of %s" % (path, schema["enum"])
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                return "%s.%s is required" % (path, key)
        for key, sub in (schema.get("properties") or {}).items():
            if key in value and (err := schema_error(value[key], sub, "%s.%s" % (path, key))):
                return err
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return next((e for i, v in enumerate(value) if (e := schema_error(v, schema["items"], "%s[%d]" % (path, i)))),
                    None)
    return None


def _git(cwd: Path, *argv: str) -> str:
    return subprocess.run(["git", *argv], cwd=cwd, capture_output=True, text=True, check=True).stdout


class HermesHost:
    def __init__(self, root: Path, broken: frozenset):
        self.root, self.broken = root, broken

    def b(self, req: str) -> bool:
        return req in self.broken

    def spawn(self, req: dict) -> dict:
        model = req.get("model") or ""
        if model.startswith(HARNESSES) and not self.b("REQ-008"):
            routed = self._harness(req)
            if routed is not None:
                return routed
            if not self.b("REQ-009"):
                return {"ok": False, "error": "harness-runner not installed: cannot run model %s" % model}
        if model.startswith(HARNESSES) and self.b("REQ-008"):
            req = {**req, "model": model.partition(":")[2]}  # the broken host drops the harness prefix
        if req.get("isolation") == "worktree" and not self.b("REQ-027"):
            return self._isolated(req)
        return self._child(req)

    def _harness(self, req: dict) -> dict | None:
        try:
            import harnessrunner
        except ImportError:
            return None
        harness, _, model = req["model"].partition(":")
        with tempfile.TemporaryDirectory() as tmp:
            step = harnessrunner.StepSpec(
                task_id="wf-%s" % req["label"], role="workflow", harness=harness, model=model,
                effort=req.get("effort"), prompt=req["prompt"], agent_type=req.get("agentType"),
                output_schema=req.get("schema"), step_file=Path(tmp) / "step.md", cwd=Path.cwd(),
                mb_path=Path.cwd() / ".memory-bank", read_only=False, idle_timeout=None, hard_timeout=None,
                session_id=None, lane="workflows", risk="low")
            return {"ok": True, "text": harnessrunner.Runner().run_step(step).reply}

    def _child(self, req: dict, prompt: str | None = None, cwd: Path | None = None) -> dict:
        from subagents.api import SubagentsAPI

        api = SubagentsAPI(cwd=(lambda: str(cwd)) if cwd else None)
        schema = req.get("schema")
        kw: dict = {"root_task": "workflows"}
        if not self.b("REQ-007"):
            kw.update(model=req.get("model"), effort=req.get("effort"))
        if schema:
            kw["schema"] = schema
        attempts, reason = (1 if not schema or self.b("REQ-030") else 3), ""
        prompt = prompt or req["prompt"]
        for _ in range(attempts):
            try:
                res = api.spawn(req.get("agentType") or "general-purpose", prompt, **kw)
            except Exception as exc:  # noqa: BLE001 - the child's failure is the agent's error
                return {"ok": False, "error": "agent failed: %s" % exc}
            if res.status == "failed":
                return {"ok": False, "error": res.line}
            text = res.line
            if res.step_file and Path(res.step_file).is_file():
                text = Path(res.step_file).read_text(encoding="utf-8").removeprefix("## Summary\n").strip()
            if not schema:
                return {"ok": True, "text": text}
            try:
                value = json.loads(text)
                reason = schema_error(value, schema) or ""
            except ValueError:
                reason = "the answer is not JSON"
            if not reason:
                return {"ok": True, "text": json.dumps(value)}
            prompt = "%s\n\nYour answer failed the schema (%s); answer with one JSON object." % (req["prompt"], reason)
        return {"ok": False, "error": "schema: %s after %d attempts" % (reason, attempts)}

    def _isolated(self, req: dict) -> dict:
        repo = Path.cwd()
        branch = "wf/%s-%s" % (re.sub(r"[^\w-]", "-", req["label"]), secrets.token_hex(3))
        tree = Path(tempfile.mkdtemp(prefix="wf-tree-")) / "tree"
        _git(repo, "worktree", "add", "-q", "-b", branch, str(tree), "HEAD")
        try:
            result = self._child(req, cwd=tree)
        finally:
            changed = _git(tree, "status", "--porcelain").strip()
            if changed:
                _git(tree, "add", "-A")
                _git(tree, "commit", "-qm", "workflow agent %s" % req["label"])
            _git(repo, "worktree", "remove", "--force", str(tree))
            shutil.rmtree(tree.parent, ignore_errors=True)
            if not changed:
                _git(repo, "branch", "-D", branch)
        return {**result, "branch": branch} if changed else result

    def gate(self, command: str, cwd: str | None = None) -> dict:
        if self.b("REQ-028"):
            return {"ok": True, "output": ""}
        # a gate is a shell command line by contract (``gate: 'npm test'``), written by the script author
        proc = subprocess.run(command, shell=True, cwd=cwd or os.getcwd(), capture_output=True, text=True,
                              timeout=1800)
        return {"ok": proc.returncode == 0, "output": (proc.stdout + proc.stderr)[-4000:]}

    def resume(self, agent_id: str, prompt: str) -> dict:
        return self._child({"label": agent_id, "prompt": prompt})

    def abort(self, agent_id: str) -> None:
        return None

    def load(self, ref: Any) -> dict:
        name = ref if isinstance(ref, str) else (ref.get("name") or ref.get("scriptPath") or "")
        path = find_saved(name, self.root, self.broken)
        return {"ok": True, "script": path.read_text(encoding="utf-8")} if path else \
            {"ok": False, "message": "no saved workflow named %s" % name}
