"""Astra review round 1 (coordinator add-on): the SOUL.md writer contract shared with soul-composer and the
memory-bank plugin (skill-memory-bank hermes/memory-bank/soul.py). Every file here is a temporary SOUL.md;
the real ~/.hermes is never touched."""

import fcntl
import logging
import os
import stat
import threading
import time

import pytest

START, END = b"<!-- orchestrator:start -->", b"<!-- orchestrator:end -->"


@pytest.fixture
def soul(tmp_path):
    return tmp_path / "SOUL.md"


@pytest.fixture(autouse=True)
def _brick(hermes):
    global BLOCK
    from subagents.orchestrator import render_soul_brick

    BLOCK = render_soul_brick()


def _sync(soul, **kw):
    from subagents.orchestrator import sync_soul

    return sync_soul(soul, **kw)


def test_bytes_outside_the_block_are_kept_with_bom_and_crlf(soul):
    soul.write_bytes(b"\xef\xbb\xbf" + START + b"\r\nold\r\n" + END + b"\r\nBe kind.\r\n")

    assert _sync(soul) is True

    assert soul.read_bytes() == b"\xef\xbb\xbf" + BLOCK.encode().replace(b"\n", b"\r\n") + b"\r\nBe kind.\r\n"


def test_a_soul_without_markers_gets_the_block_appended_and_keeps_every_byte(soul):
    soul.write_bytes(b"Be kind.\n\n\n")

    _sync(soul)

    assert soul.read_bytes() == b"Be kind.\n\n\n\n" + BLOCK.encode() + b"\n"


@pytest.mark.parametrize("data", [
    START + b"\na\n" + END + b"\n" + START + b"\nb\n" + END + b"\n",   # two pairs
    END + b"\n" + START + b"\n",                                       # out of order
    b"text " + START + b"\nold\n" + END + b"\n",                        # not on its own line
    START + b"\nold\n",                                                # no end marker
])
def test_ambiguous_markers_leave_the_file_untouched_with_a_warning(soul, caplog, data):
    soul.write_bytes(data)

    with caplog.at_level(logging.WARNING, logger="subagents.soul"):
        _sync(soul)

    assert soul.read_bytes() == data and "marker" in caplog.text


@pytest.mark.parametrize("first", [b"<!-- soul-composer: build 3fa9 -->", b"\xef\xbb\xbf  <!-- soul-composer: build 3fa9 -->"])
def test_a_composed_soul_is_never_written(soul, first):
    soul.write_bytes(first + b"\r\nBe kind.\n")

    _sync(soul)

    assert soul.read_bytes() == first + b"\r\nBe kind.\n"


def test_a_header_lookalike_after_the_first_line_is_not_the_composers(soul):
    soul.write_bytes(b"Be kind.\n<!-- soul-composer: build 3fa9 -->\n")

    _sync(soul)

    assert BLOCK.encode() in soul.read_bytes()


@pytest.mark.parametrize("data", [b"\xff\xfe broken", b"ok \xc3\x28 broken"])
def test_invalid_utf8_is_skipped(soul, data):
    soul.write_bytes(data)

    _sync(soul)

    assert soul.read_bytes() == data


def test_a_read_only_soul_is_not_replaced(soul):
    soul.write_bytes(b"Be kind.\n")
    soul.chmod(0o444)

    _sync(soul)

    assert soul.read_bytes() == b"Be kind.\n" and stat.S_IMODE(soul.stat().st_mode) == 0o444


def test_a_symlinked_soul_is_not_followed(soul, tmp_path):
    target = tmp_path / "elsewhere.md"
    target.write_bytes(b"Be kind.\n")
    soul.symlink_to(target)

    _sync(soul)

    assert target.read_bytes() == b"Be kind.\n" and soul.is_symlink()


def test_the_published_file_keeps_its_mode_and_the_lock_file_is_private(soul):
    soul.write_bytes(b"Be kind.\n")
    soul.chmod(0o640)

    _sync(soul)

    assert stat.S_IMODE(soul.stat().st_mode) == 0o640
    lock = soul.with_name("SOUL.md.lock")
    assert stat.S_ISREG(lock.lstat().st_mode) and stat.S_IMODE(lock.stat().st_mode) == 0o600
    assert not [p for p in soul.parent.iterdir() if p.name.startswith(".SOUL.md.")]


def test_a_shared_lock_file_anyone_may_write_is_refused(soul, caplog):
    soul.write_bytes(b"Be kind.\n")
    lock = soul.with_name("SOUL.md.lock")
    lock.write_bytes(b"")
    lock.chmod(0o666)

    with caplog.at_level(logging.WARNING, logger="subagents.soul"):
        _sync(soul)

    assert soul.read_bytes() == b"Be kind.\n" and "lock" in caplog.text


def _hold(soul):
    fd = os.open(soul.with_name("SOUL.md.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_a_writer_holding_the_lock_past_the_wait_leaves_the_file_to_it(soul):
    soul.write_bytes(b"Be kind.\n")
    fd = _hold(soul)
    try:
        began = time.monotonic()
        done = _sync(soul, wait=0.3)
        waited = time.monotonic() - began
    finally:
        os.close(fd)

    assert done is False and soul.read_bytes() == b"Be kind.\n" and 0.2 < waited < 2


def test_a_concurrent_writer_that_changes_the_file_under_the_lock_wins(soul):
    soul.write_bytes(b"Be kind.\n")
    fd = _hold(soul)

    def other_writer():
        time.sleep(0.2)
        soul.write_bytes(b"The composer's own text.\n")
        os.close(fd)  # releases the lock

    worker = threading.Thread(target=other_writer)
    worker.start()
    _sync(soul, wait=3)
    worker.join()

    assert soul.read_bytes() == b"The composer's own text.\n"


def _editor_save(soul, text):
    """Hermes' own SOUL editor: atomic_write_text, which takes no lock."""
    edit = soul.with_name("editor.tmp")
    edit.write_bytes(text)
    os.replace(edit, soul)


@pytest.mark.parametrize("when", ["fsync", "exchange"])
def test_an_editor_save_before_the_publishing_swap_wins(soul, monkeypatch, caplog, when):
    from subagents import soul as writer

    soul.write_bytes(b"Be kind.\n")
    real, saved = (os.fsync if when == "fsync" else writer.exchange), []

    def editor_saves_first(*args):
        if not saved:
            saved.append(True)
            _editor_save(soul, b"Edited by the user.\n")
        return real(*args)

    monkeypatch.setattr(os if when == "fsync" else writer, when, editor_saves_first)
    with caplog.at_level(logging.WARNING, logger="subagents.soul"):
        assert _sync(soul) is False

    assert saved and soul.read_bytes() == b"Edited by the user.\n" and "another writer" in caplog.text
    (kept,) = [p for p in soul.parent.iterdir() if p.name.startswith(".SOUL.md.")]  # never deleted after a swap-back
    assert str(kept) in caplog.text


def test_without_an_atomic_exchange_nothing_is_published(soul, monkeypatch):
    from subagents import soul as writer

    soul.write_bytes(b"Be kind.\n")
    monkeypatch.setattr(writer, "exchange", lambda a, b: False)

    assert _sync(soul) is False

    assert soul.read_bytes() == b"Be kind.\n"
    assert not [p for p in soul.parent.iterdir() if p.name.startswith(".SOUL.md.")]


def test_the_lock_file_is_never_deleted(soul):
    soul.write_bytes(b"Be kind.\n")

    _sync(soul)
    _sync(soul)

    assert soul.with_name("SOUL.md.lock").is_file()


def test_a_failing_render_writes_nothing(soul):
    soul.write_bytes(b"Be kind.\n")

    def broken():
        raise OSError("no brick")

    _sync(soul, render=broken)

    assert soul.read_bytes() == b"Be kind.\n"


# Astra review round 2 (soul.py:209, soul.py:204): after a swap-back the displaced file is always kept and its path
# logged (an editor may write in place to it between the exchanges); permissions and ownership are identity.

def _kept(soul):
    return [p for p in soul.parent.iterdir() if p.name.startswith(".SOUL.md.")]


def test_an_in_place_edit_between_the_two_exchanges_is_never_deleted(soul, monkeypatch, caplog):
    from subagents import soul as writer

    soul.write_bytes(b"Be kind.\n")
    real, calls = writer.exchange, []

    def racing(a, b):
        calls.append(a)
        if len(calls) == 1:
            _editor_save(soul, b"Edited by the user.\n")  # a lockless save: the swap must go back
        elif len(calls) == 2:
            with open(soul, "ab") as published:  # Hermes' TUI writes in place to the file now at SOUL.md
                published.write(b"IN-PLACE EDIT\n")
        return real(a, b)

    monkeypatch.setattr(writer, "exchange", racing)
    with caplog.at_level(logging.WARNING, logger="subagents.soul"):
        assert _sync(soul) is False

    (kept,) = _kept(soul)
    assert b"IN-PLACE EDIT" in kept.read_bytes() and str(kept) in caplog.text
    assert soul.read_bytes() == b"Edited by the user.\n"


def test_a_permission_change_after_preparation_is_never_published_over(soul, monkeypatch):
    from subagents import soul as writer

    soul.write_bytes(b"Be kind.\n")
    soul.chmod(0o644)
    real, calls = writer.exchange, []

    def tightened(a, b):
        if not calls:
            os.chmod(soul, 0o600)  # chmod keeps size and mtime: only mode/owner identity can see it
        calls.append(a)
        return real(a, b)

    monkeypatch.setattr(writer, "exchange", tightened)

    assert _sync(soul) is False
    assert stat.S_IMODE(soul.stat().st_mode) == 0o600 and soul.read_bytes() == b"Be kind.\n"
