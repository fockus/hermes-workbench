"""scripts/hermes-pytest.sh: the private pinned-pytest cache (readiness, repair, paths, hash lock).

Every test owns a cache under tmp_path; the default ~/.cache/hermes-plugins/pytest is never touched.
"""
import json
import os
import re
import textwrap

import pytest
from rt_support import (HERMES_PYTHON_SH, PINNED_PYTEST, PYTEST_TIMEOUT, SCRIPTS, assert_passed, assert_pinned_pytest,
                        clean_env, disposable_scripts, fake_hermes_env, published_copy, hermes_pytest_run, run, run_ok,
                        runtime_command_json, runtime_command_with, snapshot, trivial_test_file, where_test_file, zero_hash)

LOCK = SCRIPTS / "hermes-pytest-requirements.txt"


def test_hermes_pytest_dangling_cache_symlink_replaced_with_pinned_install(hermes_runtime, tmp_path):
    cache = tmp_path / "cache"
    cache.symlink_to(tmp_path / "cache.gone")

    assert_passed(hermes_pytest_run(tmp_path, cache))

    assert_pinned_pytest(cache)


def assert_refused_untouched(tmp_path, cache):
    test_file = trivial_test_file(tmp_path)
    before = snapshot(tmp_path)

    proc = hermes_pytest_run(tmp_path, cache, test_file=test_file)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert proc.stderr.splitlines() == [
        f"hermes-pytest.sh: refusing to replace {cache}: it is not a pytest cache link made by this runner; "
        "point HERMES_PYTEST_CACHE at another path, or remove it by hand"], proc.stderr
    assert snapshot(tmp_path) == before


def test_hermes_pytest_cache_dir_without_pytest_refused_untouched(hermes_runtime, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "keep.txt").write_text("user data")

    assert_refused_untouched(tmp_path, cache)


def test_hermes_pytest_cache_link_not_made_by_the_runner_refused_link_and_target_untouched(hermes_runtime, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "keep.txt").write_text("user data")
    cache = tmp_path / "cache"
    cache.symlink_to(tmp_path / "elsewhere")

    assert_refused_untouched(tmp_path, cache)


@pytest.mark.parametrize("missing", ["_pytest/config/__init__.py", "_pytest/junitxml.py", "pytest/__main__.py"],
                         ids=["config-package", "built-in-plugin", "module-entry"])
def test_hermes_pytest_cache_missing_an_essential_file_repaired(hermes_runtime, tmp_path, warm_install, missing):
    cache, broken = published_copy(warm_install, tmp_path)
    (broken / missing).unlink()

    assert_passed(hermes_pytest_run(tmp_path, cache))

    assert assert_pinned_pytest(cache) != broken


def test_hermes_pytest_relative_cache_path_published_as_absolute_link(hermes_runtime, tmp_path):
    proc = hermes_pytest_run(tmp_path, "sub/cache", cwd=tmp_path)

    assert_passed(proc)
    link = tmp_path / "sub" / "cache"
    assert os.path.isabs(os.readlink(link)), os.readlink(link)
    assert_pinned_pytest(link)


def test_hermes_pytest_cache_path_with_colon_used_as_one_sys_path_entry(hermes_runtime, tmp_path):
    cache = tmp_path / "with:colon" / "cache"
    report = tmp_path / "seen.json"

    assert_passed(hermes_pytest_run(tmp_path, cache, test_file=where_test_file(tmp_path, report)))

    assert json.loads(report.read_text())["file"].startswith(str(assert_pinned_pytest(cache)) + os.sep)


def test_hermes_pytest_pinned_cache_wins_over_a_pytest_in_the_hermes_env(hermes_runtime, tmp_path, warm_install):
    env_dir = tmp_path / "hermes-env"
    (env_dir / "pytest").mkdir(parents=True)
    (env_dir / "pytest" / "__init__.py").write_text("__version__ = '0.0.0'\n")
    (env_dir / "pytest" / "__main__.py").write_text("print('the Hermes env pytest ran')\n")
    output = runtime_command_with(lambda code: code.replace(
        "import hermes_bootstrap;", f"sys.path.insert(1, {str(env_dir)!r}); import hermes_bootstrap;"))
    report = tmp_path / "seen.json"

    proc = hermes_pytest_run(tmp_path, warm_install, test_file=where_test_file(tmp_path, report),
                      env=fake_hermes_env(tmp_path, output))

    assert_passed(proc)
    seen = json.loads(report.read_text())
    assert seen["version"] == PINNED_PYTEST
    assert seen["file"].startswith(str(warm_install) + os.sep), seen


def test_hermes_pytest_cold_cache_reads_runtime_command_once(hermes_runtime, tmp_path):
    env = fake_hermes_env(tmp_path, runtime_command_json())

    assert_passed(hermes_pytest_run(tmp_path, tmp_path / "cache", env=env))

    assert (tmp_path / "hermes-calls").read_text().splitlines() == ["call"]


def lock_pins():
    return dict(re.findall(r"^([A-Za-z0-9_.-]+)==(\S+)", LOCK.read_text(), flags=re.M))


def test_hermes_pytest_installs_exactly_the_hash_locked_set(hermes_runtime, tmp_path):
    assert LOCK.is_file(), f"{LOCK} (the hash-locked pytest requirements) is missing"
    assert lock_pins().get("pytest") == PINNED_PYTEST
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", LOCK.read_text())) == len(lock_pins())

    assert_passed(hermes_pytest_run(tmp_path, tmp_path / "cache"))

    install = assert_pinned_pytest(tmp_path / "cache")
    installed = {p.name.removesuffix(".dist-info").lower() for p in install.glob("*.dist-info")}
    assert installed == {f"{name.lower()}-{version}" for name, version in lock_pins().items()}


def test_hermes_pytest_tampered_lock_hash_refuses_install(hermes_runtime, tmp_path):
    assert LOCK.is_file(), f"{LOCK} (the hash-locked pytest requirements) is missing"
    copy = disposable_scripts(tmp_path, zero_hash("pytest"))
    cache = tmp_path / "cache"

    proc = run(copy / "hermes-pytest.sh", "-q", trivial_test_file(tmp_path),
               env=clean_env(HERMES_PYTEST_CACHE=str(cache)), timeout=PYTEST_TIMEOUT)

    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "hash" in proc.stderr.lower(), proc.stderr
    assert not os.path.lexists(cache)


def site_packages_listing(tmp_path):
    """{runtime site-packages dir: its entries}, as the runtime itself reports them."""
    script = tmp_path / "site_probe.py"
    script.write_text(textwrap.dedent("""
        import json, os, site, sys
        dirs = {os.path.realpath(p) for p in [*sys.path, *site.getsitepackages()]
                if p.rstrip(os.sep).endswith("site-packages") and os.path.isdir(p)}
        print(json.dumps({d: sorted(os.listdir(d)) for d in sorted(dirs)}))
    """))
    return json.loads(run_ok(HERMES_PYTHON_SH, script).stdout.strip().splitlines()[-1])


def test_hermes_pytest_pytest_from_private_cache_runtime_site_packages_untouched(hermes_runtime, tmp_path):
    cache = tmp_path / "cache"
    report = tmp_path / "seen.json"
    before = site_packages_listing(tmp_path)

    assert_passed(hermes_pytest_run(tmp_path, cache, test_file=where_test_file(tmp_path, report)))

    install = assert_pinned_pytest(cache)  # resolved only after the run published it
    assert json.loads(report.read_text())["file"].startswith(str(install) + os.sep)
    assert before, "the runtime exposes no site-packages of its own"
    assert site_packages_listing(tmp_path) == before
