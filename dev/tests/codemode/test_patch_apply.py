"""Task 12, apply side (REQ-024, REQ-036): the core tool-list hook patch and ``codemode.register_tool_filter``.

The patch is applied only to a temporary copy of the Hermes files it names; the patched copy runs in a
fresh Hermes interpreter (``scripts/hermes-python.sh``) whose finder serves those modules from the copy.
The installed Hermes is only read.
"""

import re
import sys
import types
from importlib.machinery import ModuleSpec
from pathlib import Path

import pytest
from cm_patch_fakes import PATCH, _digest, copy_fixture  # noqa: F401  (registers the `copy` fixture)
from cm_phase2_world import stock_file


def test_stale_backup_after_a_hermes_upgrade_is_not_taken_for_the_stock_file(copy, tmp_path):
    from codemode import patcher

    root, _ = copy
    installed = tmp_path / "installed" / "model_tools.py"
    installed.parent.mkdir()
    stock = (root / "model_tools.py").read_text()
    hunks = patcher.parse(PATCH.read_text())["model_tools.py"]
    installed.write_text(patcher._patched("model_tools.py", stock, hunks))
    backup = patcher.backup_path(installed)

    backup.write_text(stock)
    fitting = stock_file(installed, "model_tools.py")
    backup.write_text("# the Hermes version before `hermes update`\n" + stock)
    stale = stock_file(installed, "model_tools.py")

    assert fitting == backup and stale == installed


def test_the_phase2_world_copies_the_stock_files_of_an_already_patched_hermes(copy, tmp_path, monkeypatch):
    import cm_phase2_world as world
    from codemode import patcher

    root, targets = copy
    installed = tmp_path / "installed"
    hunks = patcher.parse(PATCH.read_text())
    for rel in targets:
        stock = (root / rel).read_text()
        (installed / rel).parent.mkdir(parents=True, exist_ok=True)
        (installed / rel).write_text(patcher._patched(rel, stock, hunks[rel]))
        patcher.backup_path(installed / rel).write_text(stock)
    monkeypatch.setattr(world, "hermes_checkout", lambda: installed)

    copied = world.hermes_copy(tmp_path / "world-copy")

    assert all((copied / rel).read_text() == (root / rel).read_text() for rel in targets)


def test_patch_applies_once_with_a_backup_of_the_original(copy):
    from codemode import patcher

    root, targets = copy
    original = {rel: (root / rel).read_bytes() for rel in targets}

    first = patcher.apply(root)
    patched = _digest(root, targets)
    second = patcher.apply(root)

    assert "applied" in first and "already" in second
    assert all((root / rel).read_bytes() != original[rel] for rel in targets)
    assert _digest(root, targets) == patched
    assert all(patcher.backup_path(root / rel).read_bytes() == original[rel] for rel in targets)


def test_patch_on_another_hermes_version_is_refused_and_changes_nothing(copy):
    from codemode import patcher

    root, targets = copy
    for rel in targets:
        text = (root / rel).read_text().replace("def get_tool_definitions", "def get_tool_definitions_legacy")
        (root / rel).write_text("# another Hermes version\n" + text)
    before = _digest(root, targets)

    with pytest.raises(patcher.PatchRefused, match="version"):
        patcher.apply(root)

    assert _digest(root, targets) == before
    assert not any(patcher.backup_path(root / rel).exists() for rel in targets)


def test_patch_whose_inserted_ids_reference_lost_its_parameter_is_refused(copy):
    from codemode import patcher

    root, targets = copy
    path = root / "model_tools.py"
    path.write_text(re.sub(r"\bids\b", "call_ids", path.read_text()))
    before = _digest(root, targets)

    with pytest.raises(patcher.PatchRefused, match="version"):
        patcher.apply(root)

    assert _digest(root, targets) == before


def test_patch_on_a_hermes_whose_call_ids_lost_session_id_is_refused(copy):
    from codemode import patcher

    root, targets = copy
    path = root / "model_tools.py"
    text = path.read_text()
    assert "    session_id: Optional[str] = None\n" in text
    path.write_text(text.replace("    session_id: Optional[str] = None\n", "    session_key: Optional[str] = None\n", 1))
    before = _digest(root, targets)

    with pytest.raises(patcher.PatchRefused, match="no file was changed"):
        patcher.apply(root)

    assert _digest(root, targets) == before
    assert not any(patcher.backup_path(root / rel).exists() for rel in targets)


def _half_imported_model_tools(monkeypatch, tmp_path, source: str, **attrs) -> list:
    """model_tools stubbed mid-import (``__spec__._initializing``); returns the names imported meanwhile."""
    origin = tmp_path / "model_tools.py"
    origin.write_text(source)
    stub = types.ModuleType("model_tools")
    stub.__spec__ = ModuleSpec("model_tools", None, origin=str(origin))
    stub.__spec__._initializing = True
    vars(stub).update(attrs)
    monkeypatch.setitem(sys.modules, "model_tools", stub)
    imported = []
    real_import = __import__

    def recording(name, *a, **k):
        imported.append(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", recording)
    return imported


_HOOKED_SOURCE = "def register_tool_filter(fn):\n    pass\n\n\ndef get_tool_definitions(session_id=None):\n    pass\n"


def test_start_check_reads_a_half_imported_model_tools_without_importing_it(monkeypatch, tmp_path):
    from codemode import patcher

    imported = _half_imported_model_tools(monkeypatch, tmp_path, _HOOKED_SOURCE)

    present = patcher.hook_present()

    assert present is True
    assert "model_tools" not in imported


def test_registration_during_model_tools_import_reaches_its_early_registry(monkeypatch, tmp_path):
    from codemode import patcher

    filters = []
    imported = _half_imported_model_tools(monkeypatch, tmp_path, _HOOKED_SOURCE,
                                          register_tool_filter=filters.append)
    fn = lambda session_id, tools: tools  # noqa: E731

    registered = patcher.register_tool_filter(fn)

    assert registered is True and filters == [fn]
    assert "model_tools" not in imported


def test_start_check_and_registration_report_a_missing_hook_on_the_unpatched_install(hermes_runtime):
    import codemode
    from codemode import patcher

    if patcher.backup_path(Path(hermes_runtime["checkout"]) / "model_tools.py").exists():
        pytest.skip("the installed Hermes carries the tool-list hook")
    assert patcher.hook_present() is False
    assert codemode.register_tool_filter(lambda session_id, tools: tools) is False


def test_apply_two_files_backups_and_bytes_unchanged_order(copy):
    from codemode import patcher

    root, targets = copy
    assert len(targets) >= 2
    marked = root / targets[0]
    marked.write_bytes(marked.read_bytes() + "\n# non-ASCII line: café — 日本\n".encode("utf-8"))
    original = {rel: (root / rel).read_bytes() for rel in targets}
    hunks = patcher.parse(PATCH.read_text(encoding="utf-8"))
    expected = {}
    for rel in targets:
        text = original[rel].decode("utf-8")
        for hunk in hunks[rel]:
            text = text.replace(hunk.old, hunk.new, 1)
        expected[rel] = text.encode("utf-8")

    first = patcher.apply(root)
    after_first = {rel: (root / rel).read_bytes() for rel in targets}
    second = patcher.apply(root)

    assert first == "applied the tool-list hook to %s (originals kept as *%s)" % (
        ", ".join(targets),
        patcher.BACKUP_SUFFIX,
    )
    assert after_first == expected
    assert {rel: patcher.backup_path(root / rel).read_bytes() for rel in targets} == original
    assert second == "the tool-list hook is already applied under %s; nothing changed" % root
    assert {rel: (root / rel).read_bytes() for rel in targets} == after_first


def test_apply_with_an_unwritable_backup_leaves_the_target_file_unchanged(copy):
    from codemode import patcher

    root, targets = copy
    target = root / targets[0]
    original = target.read_bytes()
    patcher.backup_path(target).mkdir()

    with pytest.raises(OSError):
        patcher.apply(root)

    assert target.read_bytes() == original
