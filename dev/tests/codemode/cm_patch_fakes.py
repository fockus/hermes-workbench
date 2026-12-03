"""Shared pieces of the tool-list hook patch tests: the patch path and a temporary copy of its Hermes targets."""

import hashlib
import os
import re
import shutil
from pathlib import Path

import pytest
from cm_phase2_world import stock_file

REPO = Path(__file__).resolve().parents[2]
PATCH = REPO / "codemode" / "patch" / "tool-list-hook.patch"
_RUNNER_HOME = os.environ.get("HOME", "")  # read at import, before isolated_home moves HOME


def _targets() -> list[str]:
    return re.findall(r"^\+\+\+ b/(\S+)", PATCH.read_text(), re.M)


def _digest(root: Path, targets: list[str]) -> dict:
    return {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest() for rel in targets}


@pytest.fixture(name="copy")
def copy_fixture(hermes_runtime, tmp_path):
    """A temporary copy of the Hermes files the patch names, and the installed checkout's digests."""
    checkout, targets = Path(hermes_runtime["checkout"]), _targets()
    assert targets, "the tool-list hook patch names no Hermes file"
    root = tmp_path / "hermes-copy"
    for rel in targets:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(stock_file(checkout / rel, rel), root / rel)
    live = _digest(checkout, targets)
    yield root, targets
    assert _digest(checkout, targets) == live, "the installed Hermes was modified"
