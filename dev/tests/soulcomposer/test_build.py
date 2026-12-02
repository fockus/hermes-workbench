"""Brick store and build (Task 4: REQ-001, 002, 003, 014, 016, 020) on the fixture store
tests/soulcomposer/fixtures/soul, copied into the temporary ~/.hermes/soul."""

from __future__ import annotations

import hashlib
import re
import time

import pytest
import yaml
from sc_fakes import install_store, profile, resolver

RULES = "<!-- mb-rules:start -->\n## Key rules\n- Fixture rule.\n<!-- mb-rules:end -->"
HEADER = re.compile(r"<!-- soul-composer: build ([0-9a-f]+) -->\n")


@pytest.fixture
def store(sc_home):
    return install_store(sc_home)


def _build(sc_home, force=False, texts=None):
    from soulcomposer.build import build

    results = build(sc_home, resolver({"provider:memory-bank": RULES} if texts is None else texts), force=force)
    return {r.bot: r for r in results}


def _soul(sc_home, bot):
    return (sc_home if bot == "default" else sc_home / "profiles" / bot) / "SOUL.md"


def _stamp(path):
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, st.st_size


def _brick(store, name, text):
    (store / "bricks" / ("%s.md" % name)).write_text(text, encoding="utf-8")


def _team(store, members):
    (store / "team.yaml").write_text(yaml.safe_dump({"members": members}, sort_keys=False), encoding="utf-8")


def _members(store):
    return yaml.safe_load((store / "team.yaml").read_text(encoding="utf-8"))["members"]


def test_build_writes_each_bot_its_recipe_under_a_header_with_the_body_hash(sc_home, store):
    results = _build(sc_home)

    assert {bot: r.status for bot, r in results.items()} == {"default": "written", "coder": "written"}
    for bot, order in (("default", ["# Identity", "## Key rules", "## Working rules"]),
                       ("coder", ["# Identity", "## Role: coder", "## Working rules"])):
        data = _soul(sc_home, bot).read_text(encoding="utf-8")
        match = HEADER.match(data)
        assert match, data[:80]
        body = data[match.end():]
        assert match.group(1) == hashlib.sha256(body.encode("utf-8")).hexdigest()
        at = [body.index(part) for part in order]
        assert at == sorted(at)
        assert _soul(sc_home, bot).stat().st_mode & 0o777 == 0o600
    assert "Key rules" not in _soul(sc_home, "coder").read_text(encoding="utf-8")


def test_a_second_build_without_changes_writes_nothing(sc_home, store):
    _build(sc_home)
    stamps = {bot: _stamp(_soul(sc_home, bot)) for bot in ("default", "coder")}

    results = _build(sc_home)

    assert {bot: r.status for bot, r in results.items()} == {"default": "unchanged", "coder": "unchanged"}
    assert {bot: _stamp(_soul(sc_home, bot)) for bot in ("default", "coder")} == stamps


def test_an_identity_edit_rewrites_both_bots_and_leaves_an_existing_backup_as_is(sc_home, store):
    _build(sc_home)
    before = {bot: _soul(sc_home, bot).read_bytes() for bot in ("default", "coder")}
    for bot in ("default", "coder"):
        _soul(sc_home, bot).with_name("SOUL.md.bak").write_bytes(b"an older backup\n")
    _brick(store, "identity", "# Identity\nYou are a renamed assistant.\n")

    results = _build(sc_home)

    assert {r.status for r in results.values()} == {"written"}
    for bot in ("default", "coder"):
        data = _soul(sc_home, bot).read_text(encoding="utf-8")
        assert "renamed assistant" in data and HEADER.match(data).group(1) != HEADER.match(before[bot].decode()).group(1)
        assert _soul(sc_home, bot).with_name("SOUL.md.bak").read_bytes() == b"an older backup\n"


def test_hand_edits_saved_by_force_survive_a_later_clean_rebuild(sc_home, store):
    _build(sc_home)
    edited = _soul(sc_home, "coder").read_bytes() + b"\nA line written by hand.\n"
    _soul(sc_home, "coder").write_bytes(edited)
    _build(sc_home, force=True)
    _brick(store, "identity", "# Identity\nYou are a later assistant.\n")

    results = _build(sc_home)

    assert results["coder"].status == "written"
    assert "later assistant" in _soul(sc_home, "coder").read_text(encoding="utf-8")
    backup = _soul(sc_home, "coder").with_name("SOUL.md.bak")
    assert backup.read_bytes() == edited and backup.stat().st_mode & 0o777 == 0o600


def test_a_failed_forced_write_keeps_the_hand_edits_in_soul_and_backup(sc_home, store, monkeypatch):
    from soulcomposer import build as build_mod

    _build(sc_home)
    edited = _soul(sc_home, "coder").read_bytes() + b"\nA line written by hand.\n"
    _soul(sc_home, "coder").write_bytes(edited)
    _brick(store, "identity", "# Identity\nYou are a moved assistant.\n")
    real = build_mod._atomic_write

    def failing(path, data, *args):
        if path.name == "SOUL.md":
            raise OSError(28, "No space left on device")
        real(path, data, *args)

    monkeypatch.setattr(build_mod, "_atomic_write", failing)

    results = _build(sc_home, force=True)

    assert results["coder"].status == "skipped"
    assert _soul(sc_home, "coder").read_bytes() == edited
    assert _soul(sc_home, "coder").with_name("SOUL.md.bak").read_bytes() == edited


def test_a_recipe_file_alone_is_a_recipe(sc_home, store):
    (store / "team.yaml").unlink()

    results = _build(sc_home)

    assert {bot: r.status for bot, r in results.items()} == {"coder": "written"}
    assert "## Role: coder" in _soul(sc_home, "coder").read_text(encoding="utf-8")


def test_a_hand_edited_soul_survives_a_build_and_force_replaces_it_after_a_backup(sc_home, store):
    _build(sc_home)
    edited = _soul(sc_home, "coder").read_bytes() + b"\nA line written by hand.\n"
    _soul(sc_home, "coder").write_bytes(edited)
    _brick(store, "identity", "# Identity\nYou are a moved assistant.\n")

    kept = _build(sc_home)

    assert kept["coder"].status == "hand_edited" and kept["default"].status == "written"
    assert any("coder" in w and "hand" in w for w in kept["coder"].warnings)
    assert _soul(sc_home, "coder").read_bytes() == edited

    forced = _build(sc_home, force=True)

    assert forced["coder"].status == "written"
    assert "moved assistant" in _soul(sc_home, "coder").read_text(encoding="utf-8")
    assert _soul(sc_home, "coder").with_name("SOUL.md.bak").read_bytes() == edited


def test_a_soul_without_a_header_counts_as_hand_written(sc_home, store):
    _soul(sc_home, "coder").write_text("My own SOUL.\n", encoding="utf-8")

    results = _build(sc_home)

    assert results["coder"].status == "hand_edited"
    assert _soul(sc_home, "coder").read_text(encoding="utf-8") == "My own SOUL.\n"


def test_a_missing_brick_skips_only_that_bot_and_keeps_its_soul(sc_home, store):
    profile(sc_home, "tester")
    _brick(store, "testing", "## Testing\n- Run the suite.\n")
    _team(store, _members(store) + [{"profile": "tester", "role": "tester", "zone": "tests", "host": "mac",
                                     "bricks": ["identity", "testing"]}])
    _build(sc_home)
    old = _soul(sc_home, "tester").read_bytes()
    (store / "bricks" / "testing.md").unlink()
    _brick(store, "identity", "# Identity\nYou are a changed assistant.\n")

    results = _build(sc_home)

    assert results["tester"].status == "skipped"
    assert any("testing" in w for w in results["tester"].warnings)
    assert _soul(sc_home, "tester").read_bytes() == old
    assert all("changed assistant" in _soul(sc_home, b).read_text(encoding="utf-8") for b in ("default", "coder"))


def test_a_provider_that_renders_nothing_is_omitted(sc_home, store):
    results = _build(sc_home, texts={"provider:memory-bank": None})

    assert results["default"].status == "written"
    assert "Key rules" not in _soul(sc_home, "default").read_text(encoding="utf-8")


def test_an_unresolved_provider_brick_skips_the_bot(sc_home, store):
    results = _build(sc_home, texts={})

    assert (results["default"].status, results["coder"].status) == ("skipped", "written")
    assert not _soul(sc_home, "default").exists()


@pytest.mark.parametrize("folder", ["", "bricks", "roles", "recipes"])
def test_a_store_folder_writable_by_others_is_refused(sc_home, store, folder):
    from soulcomposer.bricks import UntrustedFolder

    (store / folder).chmod(0o777)

    with pytest.raises(UntrustedFolder, match="writable by others") as refused:
        _build(sc_home)

    assert str(store / folder).rstrip("/") in str(refused.value)
    assert not _soul(sc_home, "default").exists() and not _soul(sc_home, "coder").exists()


def test_a_brick_file_writable_by_others_is_refused(sc_home, store):
    from soulcomposer.bricks import UntrustedFolder

    (store / "bricks" / "identity.md").chmod(0o666)

    with pytest.raises(UntrustedFolder, match="identity.md"):
        _build(sc_home)


def test_a_profile_name_that_leaves_the_profiles_folder_is_refused(sc_home, store):
    from soulcomposer.bricks import StoreError

    _team(store, [{"profile": "../escape", "role": "x", "zone": "x", "host": "mac", "bricks": ["identity"]}])

    with pytest.raises(StoreError, match="escape"):
        _build(sc_home)


def test_a_symlinked_soul_is_never_written(sc_home, store, tmp_path):
    target = tmp_path / "elsewhere.md"
    target.write_text("not ours\n", encoding="utf-8")
    _soul(sc_home, "coder").symlink_to(target)

    results = _build(sc_home)

    assert results["coder"].status == "refused"
    assert target.read_text(encoding="utf-8") == "not ours\n"


def test_an_oversized_build_warns_with_the_size_of_every_brick(sc_home, store):
    _brick(store, "history", "history filler line.\n" * 450)  # 9450 characters
    _brick(store, "manual", "manual filler line.\n" * 430)  # 8600 characters
    _team(store, [{"profile": "default", "role": "lead", "zone": "planning", "host": "mac",
                   "bricks": ["identity", "history", "manual"]}])
    (store / "recipes" / "coder.yaml").unlink()

    result = _build(sc_home)["default"]

    assert result.status == "written" and result.size > 18000
    text = "\n".join(result.warnings)
    assert "16000" in text and str(result.size) in text
    for name in ("identity", "history", "manual"):
        size = len((store / "bricks" / ("%s.md" % name)).read_text(encoding="utf-8").strip())
        assert any(name in w and str(size) in w for w in result.warnings), (name, size, text)


@pytest.mark.parametrize("total, warns", [(16000, False), (16001, True)])
def test_the_size_limit_counts_the_header_line(sc_home, store, total, warns):
    header = len("<!-- soul-composer: build %s -->\n" % ("0" * 64))
    _brick(store, "identity", "x" * (total - header - 1))  # the body is the brick plus its newline
    _team(store, [{"profile": "default", "role": "lead", "zone": "planning", "host": "mac", "bricks": ["identity"]}])
    (store / "recipes" / "coder.yaml").unlink()

    result = _build(sc_home)["default"]

    assert result.size == total == len(_soul(sc_home, "default").read_text(encoding="utf-8"))
    assert bool(result.warnings) is warns


def test_a_build_within_the_limit_gives_no_size_warning(sc_home, store):
    assert _build(sc_home)["default"].warnings == ()


def test_ten_bots_build_within_one_second(sc_home, store):
    members = [{"profile": "default", "role": "lead", "zone": "planning", "host": "mac",
                "bricks": ["identity", "provider:memory-bank", "working"]}]
    for n in range(9):
        profile(sc_home, "bot%d" % n)
        members.append({"profile": "bot%d" % n, "role": "coder", "zone": "z%d" % n, "host": "mac",
                        "bricks": ["identity", "coder", "working"]})
    _team(store, members)
    (store / "recipes" / "coder.yaml").unlink()

    start = time.perf_counter()
    results = _build(sc_home)
    elapsed = time.perf_counter() - start

    assert len(results) == 10 and {r.status for r in results.values()} == {"written"}
    assert elapsed <= 1.0
