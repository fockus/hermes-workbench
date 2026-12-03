"""Build against a concurrent Hermes SOUL editor (SC-TEAM: the providers' RENAME_SWAP exchange) on the fixture
store tests/soulcomposer/fixtures/soul, copied into the temporary ~/.hermes/soul."""

from __future__ import annotations

import pytest
from sc_fakes import install_store, resolver

RULES = "<!-- mb-rules:start -->\n## Key rules\n- Fixture rule.\n<!-- mb-rules:end -->"


@pytest.fixture
def store(sc_home):
    return install_store(sc_home)


def _build(sc_home):
    from soulcomposer.build import build

    return {r.bot: r for r in build(sc_home, resolver({"provider:memory-bank": RULES}))}


def _soul(sc_home, bot):
    return (sc_home if bot == "default" else sc_home / "profiles" / bot) / "SOUL.md"


def _brick(store, name, text):
    (store / "bricks" / ("%s.md" % name)).write_text(text, encoding="utf-8")


def test_an_editor_save_landing_between_read_and_publish_is_never_lost(sc_home, store, monkeypatch):
    """Hermes' SOUL editor saves by temp file + os.replace and takes no lock: such a save landing after the build
    read SOUL.md under its lock and before it published must survive (the providers' RENAME_SWAP exchange)."""
    import os
    import tempfile
    import types

    from soulcomposer import build as build_mod

    _build(sc_home)
    soul = _soul(sc_home, "coder")
    saved = b"# Saved in the Hermes SOUL editor\n"
    _brick(store, "identity", "# Identity\nYou are a moved assistant.\n")

    def mkstemp(*args, **kwargs):
        if kwargs.get("prefix") == ".SOUL.md." and kwargs.get("dir") == soul.parent and not saved_once:
            saved_once.append(True)
            side = soul.with_name("editor.tmp")
            side.write_bytes(saved)
            os.replace(side, soul)  # Hermes' atomic_write_text
        return tempfile.mkstemp(*args, **kwargs)

    saved_once: list = []
    monkeypatch.setattr(build_mod, "tempfile", types.SimpleNamespace(mkstemp=mkstemp))

    results = _build(sc_home)

    assert saved_once, "the build never prepared a new coder SOUL.md"
    assert soul.read_bytes() == saved
    assert results["coder"].status == "skipped"
    assert any("another writer" in w for w in results["coder"].warnings)
    assert results["default"].status == "written"
    assert not list(sc_home.glob(".SOUL.md.*.tmp")), "a clean publish left its temp file"


def test_an_in_place_editor_save_during_the_read_is_never_lost(sc_home, store, monkeypatch):
    """An editor writing SOUL.md in place (same inode) while the build reads it: the stat paired with the bytes
    must be the one taken before the read, so the later identity check sees the save and swaps it back."""
    import os

    _build(sc_home)
    soul = _soul(sc_home, "coder")
    saved = b"# Saved in place by an editor, longer than before\n"
    _brick(store, "identity", "# Identity\nYou are a moved assistant.\n")
    real_fdopen, edited = os.fdopen, []

    class Reader:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def fileno(self):
            return self.fh.fileno()

        def read(self):
            data = self.fh.read()
            edited.append(True)
            with open(soul, "r+b") as out:  # in place: the inode stays, mtime and size change
                out.write(saved)
                out.truncate()
            return data

    def fdopen(fd, mode="r", *args, **kwargs):
        fh = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "rb" and not edited and os.fstat(fd).st_ino == soul.stat().st_ino:
            return Reader(fh)
        return fh

    monkeypatch.setattr(os, "fdopen", fdopen)

    results = _build(sc_home)

    assert edited, "the build never read coder's SOUL.md"
    assert soul.read_bytes() == saved
    assert results["coder"].status == "skipped"
    assert results["default"].status == "written"
