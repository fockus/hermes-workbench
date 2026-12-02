"""Unit tests of the soul-composer contract checks: each one ACCEPTS the conforming reference plugin and
REJECTS the reference that violates exactly its requirement; the red reason for an absent plugin is pinned."""

from __future__ import annotations

import sys

import pytest
import sc_contract_checks_build
import sc_contract_checks_cli
import sc_contract_checks_remote
import sc_contract_checks_team
from sc_contract_harness import make_env, product_loader
from sc_contract_reference import reference_loader

GATED = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]
CHECKS = sorted(
    ((getattr(mod, name), "REQ-%s" % name.rsplit("_", 1)[1])
     for mod in (sc_contract_checks_build, sc_contract_checks_team, sc_contract_checks_cli,
                 sc_contract_checks_remote)
     for name in dir(mod) if name.startswith("check_req_")),
    key=lambda pair: pair[1],
)
IDS = [req for _, req in CHECKS]
BY_REQ = dict((req, check) for check, req in CHECKS)
# Review round 1: further wrong implementations each check must reject (REQ, variant of the reference) ...
REJECTED = [("REQ-001", "sorted"), ("REQ-003", "hash-skip"), ("REQ-005", "stale"), ("REQ-007", "roster"),
            ("REQ-009", "stale"), ("REQ-011", "clone-all"), ("REQ-012", "table"), ("REQ-013", "clobber"),
            ("REQ-013", "header-only"), ("REQ-015", "once"), ("REQ-018", "rm-old"), ("REQ-018", "bricks-only"),
            ("REQ-018", "wrong-host"),
            # review round 2
            ("REQ-003", "force-drop"), ("REQ-005", "unloaded"), ("REQ-007", "peers-only"), ("REQ-008", "soul-first"),
            ("REQ-011", "clone-from-all"), ("REQ-013", "partial")]
# ... and correct implementations of another shape each check must accept.
ACCEPTED = [("REQ-005", "probe"), ("REQ-010", "async"), ("REQ-011", "bound"), ("REQ-011", "flag-first"),
            ("REQ-016", "comma"), ("REQ-019", "platform"), ("REQ-019", "uname"),
            ("REQ-005", "bound"), ("REQ-011", "described")]


def test_checks_cover_every_gated_requirement_once():
    assert IDS == ["REQ-%03d" % n for n in GATED]


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_conforming_reference_accepted(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    check(reference_loader(env, set()), env, monkeypatch)


@pytest.mark.parametrize(("check", "req"), CHECKS, ids=IDS)
def test_check_reference_violating_its_requirement_rejected(check, req, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^%s violated: " % req):
        check(reference_loader(env, {req}), env, monkeypatch)


@pytest.mark.parametrize(("req", "variant"), REJECTED, ids=["%s:%s" % p for p in REJECTED])
def test_check_wrong_variant_rejected(req, variant, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    with pytest.raises(AssertionError, match=r"^%s violated: " % req):
        BY_REQ[req](reference_loader(env, {"%s:%s" % (req, variant)}), env, monkeypatch)


@pytest.mark.parametrize(("req", "variant"), ACCEPTED, ids=["%s:%s" % p for p in ACCEPTED])
def test_check_correct_variant_accepted(req, variant, tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    _no_real_create_profile(monkeypatch)
    BY_REQ[req](reference_loader(env, {"%s:%s" % (req, variant)}), env, monkeypatch)


def _no_real_create_profile(monkeypatch):
    """A seam installed too late would let the real create_profile run: make that a loud failure."""
    try:
        import hermes_cli.profiles as profiles
    except ImportError:
        return

    def real(*_a, **_k):
        raise RuntimeError("the real hermes_cli.profiles.create_profile was called")

    monkeypatch.setattr(profiles, "create_profile", real)


def test_product_loader_absent_plugin_reports_declared_red(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "soulcomposer", None)
    with pytest.raises(AssertionError, match=r"^REQ-001 violated: the soul-composer plugin is not loadable"):
        product_loader(env, "REQ-001")()


def test_make_env_keeps_the_real_home_out(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    import os

    assert os.environ["HOME"] == str(env.home) and os.environ["HERMES_HOME"] == str(env.hermes)
    assert os.environ["PATH"].split(os.pathsep)[0] == str(env.bin)


def test_make_env_routes_every_hermes_launch_to_the_fake(tmp_path, monkeypatch):
    import subprocess

    import sc_contract_fakes as fakes

    env = make_env(tmp_path, monkeypatch)
    for argv in (["/nonexistent/bin/hermes", "soul", "doctor"],
                 ["/nonexistent/bin/python3", "-m", "hermes_cli.main", "soul", "doctor"]):
        assert subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL).returncode == 0
    assert [c["argv"] for c in fakes.calls(env.root, "hermes")] == [["soul", "doctor"]] * 2


def test_set_host_reaches_a_cached_platform_uname(tmp_path, monkeypatch):
    import platform

    platform.uname()
    make_env(tmp_path, monkeypatch, host="mac")
    assert platform.uname().node == "mac.local"


def test_sized_reads_a_decimal_comma_with_k_as_thousands():
    assert sc_contract_checks_build._sized(["history: 9,077k chars"], 9077)
    assert not sc_contract_checks_build._sized(["history: 9,077k chars"], 9077000)


def test_reference_push_keeps_the_new_store_when_only_the_cleanup_fails(tmp_path, monkeypatch):
    import sc_contract_store as st

    env = make_env(tmp_path, monkeypatch)
    t = st.basic(env, monkeypatch)
    locked = env.remote / ".hermes" / "soul" / "locked"
    locked.mkdir(parents=True)
    (locked / "old.md").write_text("old\n", encoding="utf-8")
    locked.chmod(0o500)
    try:
        result = reference_loader(env, set())().run("push", "vps")
        identity = env.remote / ".hermes" / "soul" / "bricks" / "identity.md"
        assert result.rc == 0 and t["identity"] in identity.read_text(encoding="utf-8")
    finally:
        for path in (env.remote / ".hermes").rglob("locked"):
            path.chmod(0o755)
