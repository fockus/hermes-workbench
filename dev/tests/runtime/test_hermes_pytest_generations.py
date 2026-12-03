"""scripts/hermes-pytest.sh: immutable cache generations, requirements digest, refused cache paths.

Every test owns its cache and, where the run may damage it, its checkout (a copy of scripts/ under tmp_path).
"""
import json
import os
import shutil

import pytest
from rt_support import (UNREADABLE_PHRASE, assert_passed, assert_pinned_pytest, clean_env, disposable_scripts,
                        fake_hermes_env, finish, published_copy, hermes_pytest_run, run, shell_script, snapshot, start,
                        trivial_test_file, wait_for, where_test_file, zero_hash)

DIGEST_MARKER = ".hermes-pytest-requirements.sha256"

# Waits for <RT_DIR>/finish, then checks that the pytest it runs from is still in place.
HOLD_TEST = """
import os, pathlib, time
import pytest

def test_hold():
    here = pathlib.Path(os.environ["RT_DIR"])
    start = os.path.realpath(pytest.__file__)
    (here / (os.environ["RT_NAME"] + ".running")).write_text(start)
    deadline = time.monotonic() + 300
    while not (here / "finish").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert os.path.realpath(pytest.__file__) == start
    assert os.path.isfile(start), "the generation was moved under this running pytest"
    import _pytest.junitxml  # noqa: F401  (a module this run had not imported yet still loads)
"""

UNSAFE_CACHES = {  # case: (working dir, cache) relative to tmp_path
    "the-working-dir": ("repo", "."),
    "an-ancestor-of-the-working-dir": ("repo", ".."),
    "the-runner-checkout": ("elsewhere", "../repo"),
    "the-runner-checkout-differently-cased": ("elsewhere", "../REPO"),
    "the-runner-files-dir": ("elsewhere", "../repo/scripts"),
    "the-interpreter-dir": ("elsewhere", "../interp/bin"),
    "a-relative-link-named-like-a-generation": ("elsewhere", "../interp/bin/python3"),
}


@pytest.mark.parametrize("case", UNSAFE_CACHES.values(), ids=UNSAFE_CACHES.keys())
def test_hermes_pytest_cache_path_holding_cwd_runner_or_interpreter_refused_untouched(hermes_runtime, tmp_path, case):
    workdir, cache = case
    scripts = disposable_scripts(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    # a stand-in for a runtime's bin/python3 -> python3.14: a relative link whose name matches '<cache>.'
    interpreter = shell_script(tmp_path / "interp" / "bin" / "python3.14", f'exec "{hermes_runtime["python"]}" "$@"\n')
    (tmp_path / "interp" / "bin" / "python3").symlink_to("python3.14")
    test_file = trivial_test_file(tmp_path / "repo")
    if not os.path.lexists(tmp_path / workdir / cache):
        pytest.skip("a case-sensitive file system: the differently-cased path names nothing")
    before = snapshot(tmp_path)

    proc = run(scripts / "hermes-pytest.sh", "-q", test_file, cwd=tmp_path / workdir, timeout=300,
               env=clean_env(HERMES_PYTEST_CACHE=cache, HERMES_PYTHON=str(interpreter)))

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "refusing to replace" in proc.stderr and "not a pytest cache link made by this runner" in proc.stderr, \
        proc.stderr
    assert snapshot(tmp_path) == before


def test_hermes_pytest_plain_dir_generation_for_these_requirements_used_in_place(hermes_runtime, tmp_path,
                                                                                warm_install):
    cache = tmp_path / "cache"
    shutil.copytree(warm_install, cache, symlinks=True)
    report = tmp_path / "seen.json"
    before = snapshot(cache)

    assert_passed(hermes_pytest_run(tmp_path, cache, test_file=where_test_file(tmp_path, report)))

    assert json.loads(report.read_text())["file"].startswith(str(cache.resolve()) + os.sep)
    assert snapshot(cache) == before


PLAIN_INSTALLS = {  # how a plain-dir pytest install at the cache path differs from these requirements
    "digest-of-other-requirements": lambda install: (install / DIGEST_MARKER).write_text("0" * 64 + "\n"),
    "older-runner-install-without-digest": lambda install: (install / DIGEST_MARKER).unlink(missing_ok=True),
}


@pytest.mark.parametrize("make_stale", PLAIN_INSTALLS.values(), ids=PLAIN_INSTALLS.keys())
def test_hermes_pytest_plain_dir_pytest_install_never_moved_repair_refused(hermes_runtime, tmp_path, warm_install,
                                                                           make_stale):
    cache = tmp_path / "cache"
    shutil.copytree(warm_install, cache, symlinks=True)
    make_stale(cache)
    test_file = trivial_test_file(tmp_path)
    before = snapshot(tmp_path)

    proc = hermes_pytest_run(tmp_path, cache, test_file=test_file)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "refusing to replace" in proc.stderr, proc.stderr
    assert snapshot(tmp_path) == before  # moved nowhere, nothing installed beside it


def test_hermes_pytest_rebuild_for_other_pins_leaves_a_running_generation_in_place(hermes_runtime, tmp_path,
                                                                                   warm_install):
    cache, first = published_copy(warm_install, tmp_path)
    other = disposable_scripts(tmp_path, lambda text: text + "# another checkout's pins\n")
    hold = tmp_path / "test_hold.py"
    hold.write_text(HOLD_TEST)
    report = tmp_path / "seen.json"
    a = start(["-q", "-p", "no:cacheprovider", hold], clean_env(HERMES_PYTEST_CACHE=str(cache), RT_DIR=str(tmp_path),
                                                                RT_NAME="a"))
    try:
        wait_for((tmp_path / "a.running").exists, [a], what="A running its pytest")
        b = hermes_pytest_run(tmp_path, cache, script=other / "hermes-pytest.sh", test_file=where_test_file(tmp_path, report))
    finally:
        (tmp_path / "finish").touch()
    rc_a, out_a = finish(a)

    assert_passed(b)
    assert rc_a == 0, out_a
    assert (tmp_path / "a.running").read_text().startswith(str(first) + os.sep)
    second = assert_pinned_pytest(cache)
    assert second != first, "a cache built for other requirements was reused"
    assert json.loads(report.read_text())["file"].startswith(str(second) + os.sep)


def test_hermes_pytest_generation_records_the_requirements_digest(hermes_runtime, warm_install):
    assert (warm_install / DIGEST_MARKER).is_file(), sorted(p.name for p in warm_install.iterdir())


def test_hermes_pytest_generation_without_requirements_digest_rebuilt(hermes_runtime, tmp_path, warm_install):
    cache, first = published_copy(warm_install, tmp_path)
    (first / DIGEST_MARKER).unlink(missing_ok=True)

    assert_passed(hermes_pytest_run(tmp_path, cache))

    assert assert_pinned_pytest(cache) != first


def test_hermes_pytest_warm_cache_with_changed_dependency_hash_not_reused(hermes_runtime, tmp_path, warm_install):
    cache, first = published_copy(warm_install, tmp_path)
    tampered = disposable_scripts(tmp_path, zero_hash("pluggy"))

    proc = hermes_pytest_run(tmp_path, cache, script=tampered / "hermes-pytest.sh")

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "hash" in proc.stderr.lower(), proc.stderr
    assert os.path.realpath(cache) == str(first)  # nothing replaced the published generation


def test_hermes_pytest_warm_cache_rebuilt_when_requirements_change_but_pytest_pin_does_not(hermes_runtime, tmp_path,
                                                                                         warm_install):
    cache, first = published_copy(warm_install, tmp_path)
    edited = disposable_scripts(tmp_path, lambda text: text.replace("# The pytest", "# The pinned pytest", 1))

    assert_passed(hermes_pytest_run(tmp_path, cache, script=edited / "hermes-pytest.sh"))

    assert assert_pinned_pytest(cache) != first
    assert (first / "pytest" / "__init__.py").is_file()  # the replaced generation stays for its runners


def test_hermes_pytest_malformed_runtime_command_leaves_cache_untouched(hermes_runtime, tmp_path):
    area = tmp_path / "area"
    area.mkdir()
    (area / "cache").symlink_to(area / "cache.gone")  # a link a repair would replace
    env = fake_hermes_env(tmp_path, json.dumps([hermes_runtime["python"], "-I"]) + "\n")
    before = snapshot(area)

    proc = hermes_pytest_run(tmp_path, area / "cache", env=env)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert UNREADABLE_PHRASE in proc.stderr
    assert snapshot(area) == before
