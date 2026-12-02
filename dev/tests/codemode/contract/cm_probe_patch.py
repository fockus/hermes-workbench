"""Observations for REQ-023..REQ-025 and REQ-036 (core patch, only mode, fallback, foreign tool filter).

Phase 2 surface used here: ``codemode/patch/tool-list-hook.patch`` (a unified diff against the Hermes
checkout); ``codemode.patcher.apply(root) -> str`` applies it to the Hermes files under ``root``,
keeps a backup of the original bytes and raises when the files are not the Hermes version the patch
was made for (the check reads only the files the patch names); the patched
``model_tools.get_tool_definitions`` takes ``session_id=`` and runs every filter registered through
``codemode.register_tool_filter`` on the assembled list and on the raw tool_search catalog.
The real Hermes install is only read: patches go to a temporary copy.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from cm_contract_bench import REPO, bench, import_product, plugin, product_attr
from cm_contract_support import breach, prerequisite

PATCH = REPO / "codemode" / "patch" / "tool-list-hook.patch"
DRIVER = Path(__file__).with_name("cm_patch_driver.py")
_RUNNER_HOME = os.environ.get("HOME", "")  # read at import, before bench() moves HOME


def _driver_env() -> dict:
    """The runner's HOME and HERMES_HOME: the Hermes bootstrap runs before the driver and would give a
    temporary home a dependency sync of its own (subagents/SPIKE.md § 9); the driver moves HERMES_HOME itself."""
    env = {**os.environ, "HOME": _RUNNER_HOME}
    runner_home = os.environ.get("_HERMES_TESTS_RUNNER_HOME")  # set by tests/conftest.py
    if runner_home:
        env["HERMES_HOME"] = runner_home
    else:
        env.pop("HERMES_HOME", None)
    return env


def _checkout() -> Path:
    import model_tools

    return Path(model_tools.__file__).resolve().parent


def _targets(req: str) -> list[str]:
    if not PATCH.is_file():
        breach(req, "%s is missing" % PATCH.relative_to(REPO))
    targets = re.findall(r"^\+\+\+ b/(\S+)", PATCH.read_text(), re.M)
    if not targets:
        breach(req, "the tool-list hook patch names no Hermes file")
    return targets


def _copy(targets: list[str], root: Path) -> Path:
    for rel in targets:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_checkout() / rel, root / rel)
    return root


def _digest(root: Path, targets: list[str]) -> dict:
    return {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest() for rel in targets}


def _apply(req: str):
    patcher = import_product(req, "codemode.patcher", fresh=False)
    return product_attr(req, patcher, "apply")


def observe_req_024(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        ctx = plugin(b, "REQ-024")
        targets, live = _targets("REQ-024"), _checkout()
        live_before = _digest(live, targets)
        root = _copy(targets, tmp_path / "hermes-copy")
        original = {rel: (root / rel).read_bytes() for rel in targets}
        apply = _apply("REQ-024")
        apply(root)
        after_first = _digest(root, targets)
        apply(root)
        changed = [rel for rel in targets if (root / rel).read_bytes() != original[rel]]
        pool = [p for d in (root, b.env.hermes_home) for p in d.rglob("*") if p.is_file()]
        backup = all(any(p.read_bytes() == original[rel] for p in pool if p != root / rel) for rel in changed)
        other = _copy(targets, tmp_path / "hermes-other")
        for rel in targets:
            text = (other / rel).read_text().replace("def get_tool_definitions", "def get_tool_definitions_legacy")
            (other / rel).write_text("# another Hermes version\n" + text)
        mutated = _digest(other, targets)
        try:
            status = apply(other)
            refused = isinstance(status, str) and re.search(r"(?i)refus|mismatch|version|unsupported", status) is not None
        except Exception:
            refused = True
        return {"changed_files": changed, "after_first": after_first, "after_second": _digest(root, targets),
                "backup_found": bool(changed) and backup, "mismatch_refused": refused,
                "mismatch_unchanged": _digest(other, targets) == mutated, "live_unchanged": _digest(live, targets) == live_before,
                "cli_has_patch": ctx.cli_parses("patch")}


def _drive(req: str, tmp_path: Path, settings: dict, target: str, foreign_filter: bool) -> dict:
    targets = _targets(req)
    root = _copy(targets, tmp_path / "hermes-patched")
    _apply(req)(root)
    modules = {rel[:-3].replace("/", ".").removesuffix(".__init__"): str(root / rel) for rel in targets if rel.endswith(".py")}
    home = tmp_path / "driver-home"
    home.mkdir()
    payload = json.dumps({"home": str(home), "user_home": os.environ["HOME"], "modules": modules, "settings": settings, "target": target,
                          "filter": foreign_filter})
    proc = subprocess.run(["bash", str(REPO / "scripts" / "hermes-python.sh"), str(DRIVER), payload], cwd=REPO,
                          env=_driver_env(), capture_output=True, text=True, timeout=600)
    found = re.search(r"^CM_DRIVER_JSON=(.*)$", proc.stdout, re.M)
    if not found:
        prerequisite("the patched-Hermes driver printed no result (exit %d): %s" % (proc.returncode, proc.stderr[-800:]))
    out = json.loads(found.group(1))
    if "error" in out:
        breach(req, "the patched Hermes failed: %s" % out["error"])
    return out


def observe_req_023(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        plugin(b, "REQ-023")
        out = _drive("REQ-023", tmp_path, {"mode": "only"}, "read_file", False)
        return {"only_list": out["list_a"], "base_list": out["base"], "code_names": ["read_file", "search_files", "web_search"],
                "direct_names": ["terminal", "clarify"]}


def observe_req_036(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        plugin(b, "REQ-036")
        out = _drive("REQ-036", tmp_path, {"mode": "on"}, "read_file", True)
        return {"target": "read_file", **{k: out[k] for k in ("list_a", "list_a_again", "list_b", "catalog_a",
                                                             "catalog_b", "search_a")}}


def observe_req_025(tmp_path, monkeypatch) -> dict:
    import model_tools

    if "session_id" in inspect.signature(model_tools.get_tool_definitions).parameters:
        prerequisite("the installed Hermes already carries the tool-list hook; REQ-025 needs an unpatched install")
    with bench(tmp_path, monkeypatch) as b:
        before = {e.name for e in b.registry.get_all_entries()}
        ctx = plugin(b, "REQ-025", settings={"mode": "only"})
        first = ctx.run("1", "cm-s25")
        warnings = "\n".join([*b.env.warnings, *ctx.injected, *ctx.rendered_sections(), first["raw"]])
        after = {e.name for e in b.registry.get_all_entries()}
        return {"registered": list(ctx.tools), "doctor": ctx.cli_run("doctor"), "warnings": warnings,
                "removed": sorted(before - after)}
