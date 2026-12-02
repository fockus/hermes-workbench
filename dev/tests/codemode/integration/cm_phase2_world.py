"""Shared world of the code-mode phase 2 scenario tests (integration test_phase2.py, e2e test_cm_e2e.py).

External boundaries only: an issue tracker behind two fake tools, the human approving or refusing a terminal
command (the CLI approval callback), and a temporary copy of the Hermes files the tool-list hook patch names,
which a fresh Hermes interpreter (``scripts/hermes-python.sh``) runs; the installed Hermes is only read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
PATCH = REPO / "codemode" / "patch" / "tool-list-hook.patch"
FILTER_DRIVER = REPO / "tests" / "codemode" / "contract" / "cm_patch_driver.py"  # frozen; only run here
_RUNNER_HOME = os.environ.get("HOME", "")  # read at import, before a fixture moves HOME
ISSUES = ["issue-%02d" % i for i in range(40)]
LOST, EDITOR, EDITED = "issue-07", "issue-20", "issue-25"  # a lost response; writing EDITOR edits EDITED

BULK_SCRIPT = '''
items = [{"id": "issue-%02d" % i, "version": 1} for i in range(40)]

async def write(item, retry_key):
    await tools.cm_issue_label(id=item["id"], label="triaged", retry_key=retry_key)

async def verify(item):
    row = await tools.cm_issue_get(id=item["id"])
    if row["version"] != item["version"]:
        return "changed"
    return "applied" if row["label"] == "triaged" else "not_applied"

out = await bulk(items, write, verify, lambda it: it["id"])
[out["confirmed"], out["verify_failed"], out["unknown"], out["not_processed"], len(out["journal"])]
'''
LOOP_150 = "for i in range(150):\n    await tools.cm_p2_echo(i=i)\n'done'"
BUSY = "# codemode: seconds=1\nwhile True:\n    pass\n"


class IssueTracker:
    """40 issues at version 1; the label write of LOST loses its response once, the write of EDITOR has
    someone else edit EDITED (its version moves on)."""

    def __init__(self):
        self.rows = {i: {"version": 1, "label": "new"} for i in ISSUES}
        self.writes: Counter = Counter()
        self.retry_keys: dict[str, str] = {}
        self._lose = {LOST}

    def get(self, args: dict) -> dict:
        return {"id": args["id"], **self.rows[args["id"]]}

    def label(self, args: dict) -> dict:
        issue = args["id"]
        self.writes[issue] += 1
        self.retry_keys[issue] = args.get("retry_key")
        self.rows[issue]["label"] = args["label"]
        if issue == EDITOR:
            self.rows[EDITED]["version"] += 1
        if issue in self._lose:
            self._lose.discard(issue)
            raise TimeoutError("the tracker took the write but its response was lost")
        return {"ok": True}

    def install(self, fake_tools) -> None:
        fake_tools.add("cm_issue_get", self.get, {"id": {"type": "string"}}, required=["id"],
                       description="Read one tracker issue: id, version and label.")
        fake_tools.add("cm_issue_label", self.label, {"id": {"type": "string"}, "label": {"type": "string"},
                                                       "retry_key": {"type": "string"}},
                       required=["id", "label"], description="Set the label of one tracker issue.")


def bulk_outcome(value: list) -> dict:
    confirmed, verify_failed, unknown, not_processed, journal = value
    return {"confirmed": confirmed, "verify_failed": verify_failed, "unknown": unknown,
            "not_processed": not_processed, "journal": journal}


def expected_first_run() -> dict:
    cut = ISSUES.index(EDITED)
    return {"confirmed": [i for i in ISSUES[:cut] if i != LOST], "verify_failed": [], "unknown": [LOST],
            "not_processed": ISSUES[cut:]}


def manual_approvals(monkeypatch) -> None:
    """An interactive CLI session in manual approval mode with no approval remembered: a human answers."""
    import tools.approval as approval
    from tools import approval_context

    for key in ("HERMES_EXEC_ASK", "HERMES_GATEWAY_SESSION", "HERMES_SESSION_PLATFORM", "HERMES_CRON_SESSION",
                "HERMES_YOLO_MODE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval, "_session_approved", {})
    monkeypatch.setattr(approval, "_permanent_approved", set())
    monkeypatch.setattr(approval, "_denial_tally", {})


def refusal_case(tmp_path: Path):
    """Three folders and their ``rm -rf`` commands (dangerous, so approved by a human), a user who refuses
    the second, the script that runs them in a try/except, and what the user was asked."""
    folders = [tmp_path / name for name in ("remove-me", "keep-me", "keep-me-too")]
    for folder in folders:
        folder.mkdir()
    commands = ["rm -rf %s" % shlex.quote(str(folder)) for folder in folders]
    asked: list[str] = []

    def user(command, description, **kw):
        asked.append(command)
        return "deny" if command == commands[1] else "once"

    code = ("out = []\nfor c in %r:\n    try:\n        await tools.terminal(command=c)\n"
            "        out.append('ran')\n    except Exception as e:\n        out.append('refused')\nout" % commands)
    return folders, commands, user, code, asked


def hermes_checkout() -> Path:
    import model_tools

    return Path(model_tools.__file__).resolve().parent


def patch_targets() -> list[str]:
    return re.findall(r"^\+\+\+ b/(\S+)", PATCH.read_text(), re.M)


def digest(root: Path) -> dict:
    return {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest() for rel in patch_targets()}


def stock_file(path: Path, rel: str) -> Path:
    """The stock file: its codemode backup only while the current patch on it reproduces the installed file;
    after a Hermes upgrade the backup is stale, so the installed file is used and a misfit is refused."""
    from codemode import patcher

    backup = patcher.backup_path(path)
    if backup.exists():
        try:
            fits = patcher._patched(rel, backup.read_text(), patcher.parse(PATCH.read_text())[rel]) == path.read_text()
        except patcher.PatchRefused:
            fits = False
        if fits:
            return backup
    return path


def hermes_copy(root: Path) -> Path:
    """A temporary copy of the stock Hermes files the patch names (the backups of an already patched install)."""
    checkout = hermes_checkout()
    for rel in patch_targets():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(stock_file(checkout / rel, rel), root / rel)
    return root


def foreign_filter_run(root: Path, tmp_path: Path, target: str) -> dict:
    """The frozen contract driver on the patched copy: codemode registered in on mode, a foreign filter
    hiding ``target`` from session S-A; lists, raw catalogs and a tool_search of S-A and S-B."""
    modules = {rel[:-3].replace("/", "."): str(root / rel) for rel in patch_targets()}
    home = tmp_path / "driver-home"
    home.mkdir()
    payload = {"home": str(home), "user_home": os.environ["HOME"], "modules": modules,
               "settings": {"mode": "on"}, "target": target, "filter": True}
    env = {**os.environ, "HOME": _RUNNER_HOME}
    env.pop("HERMES_HOME", None)
    if os.environ.get("_HERMES_TESTS_RUNNER_HOME"):
        env["HERMES_HOME"] = os.environ["_HERMES_TESTS_RUNNER_HOME"]
    proc = subprocess.run(["bash", str(REPO / "scripts" / "hermes-python.sh"), str(FILTER_DRIVER),
                           json.dumps(payload)], cwd=REPO, env=env, capture_output=True, text=True, timeout=600)
    found = re.search(r"^CM_DRIVER_JSON=(.*)$", proc.stdout, re.M)
    assert found, "the patched-Hermes driver failed (exit %d): %s" % (proc.returncode, proc.stderr[-1500:])
    out = json.loads(found.group(1))
    assert "error" not in out, out["error"]
    return out


def write_settings(hermes_home: Path, settings: dict) -> None:
    """config.yaml of the temporary home with the codemode plugin settings (``ctx.get_config``)."""
    import yaml

    (hermes_home / "config.yaml").write_text(yaml.safe_dump(
        {"plugins": {"entries": {"codemode": {"settings": settings}}}}))
