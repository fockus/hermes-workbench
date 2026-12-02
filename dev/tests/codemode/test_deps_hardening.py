"""Dependency handling (hardening G9): the readiness handshake works from a path with spaces,
status works on read-only storage, the client is imported from the validated folder at activation
(a later search-path change cannot swap it), and the installer replaces the folder and asks for a
Hermes restart (a running Hermes keeps the client it loaded)."""

import subprocess
import sys
from pathlib import Path

from test_deps import PINNED, REAL, _fake_pip, _site

from codemode import deps

REPO = Path(__file__).resolve().parents[2]


def test_deps_handshake_works_from_a_path_with_spaces(tmp_path):
    spaced = tmp_path / "with spaces in it"
    spaced.mkdir()
    folder = spaced / REAL.name
    folder.symlink_to(REAL, target_is_directory=True)

    assert deps._handshake(folder, folder / "bin" / "monty") is None


def test_deps_status_works_on_read_only_storage(tmp_path, monkeypatch):
    storage = tmp_path / "read-only"
    storage.mkdir()
    (storage / REAL.name).symlink_to(REAL, target_is_directory=True)
    monkeypatch.setattr(deps, "DEPS_ROOT", storage)
    storage.chmod(0o555)
    try:
        found = deps.status()
    finally:
        storage.chmod(0o755)

    assert found.ok, found.problem


ACTIVATE_THEN_SHADOW = """
import os, sys
sys.path.insert(0, sys.argv[1])
from codemode import deps
found = deps.activate()
shadow = os.path.join(sys.argv[2], "pydantic_monty")
os.makedirs(shadow)
open(os.path.join(shadow, "__init__.py"), "w").close()
sys.path.insert(0, sys.argv[2])  # the search path changes before the first use
print(found.ok, deps.client().__file__)
"""


def test_deps_client_comes_from_the_folder_validated_at_activation(tmp_path):
    done = subprocess.run([sys.executable, "-I", "-c", ACTIVATE_THEN_SHADOW, str(REPO), str(tmp_path / "shadow")],
                          capture_output=True, text=True, timeout=60)

    ok, origin = (done.stdout.split(" ", 1) + [""])[:2]
    assert done.returncode == 0, done.stderr[-500:]
    assert ok == "True" and Path(origin.strip()).resolve().is_relative_to(REAL.resolve())


def test_deps_install_replaces_the_folder_and_tells_the_user_to_restart_hermes(tmp_path, monkeypatch, capsys):
    current = _site(tmp_path, sys.version_info, "1.5.0")
    (current / "marker").write_text("old")
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    ran = _fake_pip(monkeypatch)

    code = deps.main(["install"])
    printed = capsys.readouterr().out

    assert code == 0 and len(ran) == 1 and deps.status().version == PINNED
    assert not (current / "marker").exists() and "restart Hermes" in printed
    assert sorted(p.name for p in tmp_path.glob(current.name + "*")) == [current.name, current.name + ".lock"]
