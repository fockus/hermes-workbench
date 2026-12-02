"""Pinned pydantic-monty per interpreter in codemode/.deps/cp<XY> (spec Task 3, REQ-002)."""

import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from codemode import deps

REAL = deps.folder_for()  # this interpreter's installed folder (scripts/codemode-deps.sh)


def link(src, dst):
    """A hard link where the file system allows one (never written through), else a copy."""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)

LOCK = Path(deps.__file__).resolve().parent / "requirements.lock"
PINNED = "1.6.0"


def _dist(folder: Path, name: str, version: str, files: tuple = ()) -> None:
    info = folder / ("%s-%s.dist-info" % (name.replace("-", "_"), version))
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: %s\nVersion: %s\n" % (name, version))
    (info / "RECORD").write_text("".join("%s,," % f + "\n" for f in (info.name + "/METADATA",) + files))


CLIENT_FILES = ("pydantic_monty/__init__.py", "pydantic_monty/_monty.cpython-314-darwin.so")


def _site(root: Path, version_info: tuple, version: str | None, binary: bool = True,
          parts: dict | None = None, native: bool = True, executable: bool = True) -> Path:
    """A fake --target folder as pip leaves it: dist-info (with RECORD) of the metapackage, its client
    and runtime distributions (``parts`` overrides their versions, None leaves one out), the client's
    package with its native extension and the worker binary."""
    folder = root / ("cp%d%d" % version_info[:2])
    folder.mkdir(parents=True)
    if version:
        _dist(folder, "pydantic-monty", version)
        for name, part in {"pydantic-monty-client": version, "pydantic-monty-runtime": version, **(parts or {})}.items():
            if part:
                _dist(folder, name, part, CLIENT_FILES if name.endswith("client") else ("../../bin/monty",))
        (folder / "pydantic_monty").mkdir()
        (folder / "pydantic_monty" / "__init__.py").write_text("")
        if native:
            (folder / CLIENT_FILES[1]).write_bytes(b"\x7fELF")
    if binary:
        (folder / "bin").mkdir()
        (folder / "bin" / "monty").write_text("")
        (folder / "bin" / "monty").chmod(0o755 if executable else 0o644)
    return folder


def _assert_install_command(command: str, folder: Path) -> None:
    """Every advertised install or repair goes through the managed installer (lock, staging, checks)."""
    assert shlex.split(command) == [sys.executable, "-I", str(Path(deps.__file__).resolve()), "install"]
    assert "pip" not in command and str(folder.parent) in str(deps.DEPS_ROOT)


def test_status_matching_version_ok_and_activate_puts_folder_on_sys_path(tmp_path, monkeypatch):
    folder = _site(tmp_path, sys.version_info, PINNED)
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if ".deps" not in p])
    monkeypatch.delitem(sys.modules, "pydantic_monty", raising=False)

    found = deps.activate()

    assert found.ok and found.version == PINNED and found.problem is None
    assert found.folder == folder and found.binary == folder / "bin" / "monty"
    assert str(folder) in sys.path


def test_status_missing_package_not_ok_with_exact_install_command(tmp_path, monkeypatch):
    folder = _site(tmp_path, sys.version_info, None, binary=False)
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))

    found = deps.activate()

    assert not found.ok and found.version is None
    assert "missing" in found.problem
    _assert_install_command(found.install_command, folder)
    assert str(folder) not in sys.path


def test_status_wrong_version_not_ok_names_version_and_install_command(tmp_path, monkeypatch):
    folder = _site(tmp_path, sys.version_info, "1.5.0")
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)

    found = deps.status()

    assert not found.ok and found.version == "1.5.0"
    assert "1.5.0" in found.problem and PINNED in found.problem
    _assert_install_command(found.install_command, folder)


def test_status_without_worker_binary_not_ok(tmp_path, monkeypatch):
    _site(tmp_path, sys.version_info, PINNED, binary=False)
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)

    found = deps.status()

    assert not found.ok and "monty" in found.problem


def test_status_cp314_and_cp313_folders_stay_separate(tmp_path, monkeypatch):
    cp314 = _site(tmp_path, (3, 14), PINNED)
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)

    on_314 = deps.status(version_info=(3, 14))
    on_313 = deps.status(version_info=(3, 13))

    assert on_314.ok and on_314.folder == cp314
    assert not on_313.ok and on_313.folder == tmp_path / "cp313"
    _assert_install_command(on_313.install_command, tmp_path / "cp313")


def _lock_requirements() -> dict[str, tuple[str, list[str]]]:
    text = LOCK.read_text().replace("\\\n", " ")
    reqs = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.match(r"([A-Za-z0-9_.-]+)==([0-9][^\s;]*)", line)
        assert match, "unpinned requirement line: %r" % line
        reqs[match.group(1).lower()] = (match.group(2), re.findall(r"--hash=sha256:([0-9a-f]{64})", line))
    return reqs


def test_lock_pins_every_package_with_hashes():
    reqs = _lock_requirements()

    assert set(reqs) == {"pydantic-monty", "pydantic-monty-client", "pydantic-monty-runtime", "typing-extensions"}
    for name in ("pydantic-monty", "pydantic-monty-client", "pydantic-monty-runtime"):
        assert reqs[name][0] == PINNED, name
    for name, (_, hashes) in reqs.items():
        assert hashes and len(hashes) == len(set(hashes)), name
    # client: cp313 + cp314 x macOS arm64/x86_64 + Linux x86_64/aarch64; runtime: the four platforms
    assert len(reqs["pydantic-monty-client"][1]) == 8
    assert len(reqs["pydantic-monty-runtime"][1]) == 4


def test_status_checks_the_client_and_runtime_distributions_too(tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    _site(tmp_path / "a", sys.version_info, PINNED, parts={"pydantic-monty-client": "1.5.0"})
    _site(tmp_path / "b", sys.version_info, PINNED, parts={"pydantic-monty-runtime": None})

    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path / "a")
    client = deps.status()
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path / "b")
    runtime = deps.status()

    assert not client.ok and "pydantic-monty-client 1.5.0" in client.problem and PINNED in client.problem
    assert not runtime.ok and "pydantic-monty-runtime" in runtime.problem and "missing" in runtime.problem


def test_a_non_executable_worker_or_a_client_without_native_code_is_not_ready(tmp_path, monkeypatch):
    _site(tmp_path / "a", sys.version_info, PINNED, executable=False)
    _site(tmp_path / "b", sys.version_info, PINNED, native=False)

    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path / "a")
    worker = deps.status()
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path / "b")
    client = deps.status()

    assert not worker.ok and "executable" in worker.problem
    assert not client.ok and "_monty" in client.problem


def test_activate_refuses_a_monty_client_imported_from_another_origin(tmp_path, monkeypatch):
    _site(tmp_path, sys.version_info, PINNED)
    other = tmp_path / "elsewhere"
    (other / "pydantic_monty").mkdir(parents=True)
    (other / "pydantic_monty" / "__init__.py").write_text("")
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    monkeypatch.delitem(sys.modules, "pydantic_monty", raising=False)
    monkeypatch.setattr(sys, "path", [str(other)] + [p for p in sys.path if ".deps" not in p])

    shadowed = deps.activate()
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(other)])
    monkeypatch.setitem(sys.modules, "pydantic_monty", type(sys)("pydantic_monty"))
    sys.modules["pydantic_monty"].__file__ = str(other / "pydantic_monty" / "__init__.py")
    loaded = deps.activate()

    for found in (shadowed, loaded):
        assert not found.ok and str(other / "pydantic_monty") in found.problem


def _fake_pip(monkeypatch, complete: bool = True, delay: float = 0.0) -> list:
    """pip stand-in: writes a fake --target site (complete or without the worker) into its target."""
    import threading
    import time

    ran, lock = [], threading.Lock()

    def run(argv, check, **kw):
        if "--target" not in argv:  # the readiness handshake: run for real
            return real_run(argv, check=check, **kw)
        target = Path(argv[argv.index("--target") + 1])
        with lock:
            ran.append(target)
        time.sleep(delay)
        if complete:  # what pip leaves: the real locked wheels (hard links of this checkout's folder)
            shutil.copytree(REAL, target, copy_function=link, dirs_exist_ok=True)
        else:
            staged = target.parent / ("pip-%d" % len(ran))
            _site(staged, sys.version_info, PINNED, binary=False)
            for item in (staged / ("cp%d%d" % sys.version_info[:2])).iterdir():
                item.rename(target / item.name)
        return None

    real_run = deps.subprocess.run

    monkeypatch.setattr(deps.subprocess, "run", run)
    return ran


def test_two_concurrent_installs_both_end_with_one_working_installation(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    ran = _fake_pip(monkeypatch, delay=0.3)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: deps.install(), range(2)))

    assert all(r.ok for r in results) and deps.status().ok
    assert len(ran) == 1  # the second installer found the first one's result under the lock


def test_a_broken_staged_install_never_replaces_the_installation_in_place(tmp_path, monkeypatch):
    current = _site(tmp_path, sys.version_info, "1.5.0")
    (current / "marker").write_text("old")
    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path)
    _fake_pip(monkeypatch, complete=False)

    result = deps.install()

    assert not result.ok and "monty" in result.problem
    assert (current / "marker").read_text() == "old" and deps.status().version == "1.5.0"
