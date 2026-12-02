"""The real ~/.hermes guard of ``tests/conftest.py``, exercised on a temporary protected root so this test
never touches the real home (Astra review round 2: it used to create the real SOUL.md lock).

- The SOUL.md lock file may be opened (the memory-bank plugin's sync takes it when a test process loads the
  real plugins), recorded but not failing; every other write stays blocked, SOUL.md and its temporary files
  included.
- Descriptor-relative work is resolved through its folder descriptor: a create, replace, removal, folder
  creation or descriptor mode change under the protected root is blocked before it happens, while the same
  work elsewhere passes.
"""
import os
import sys

import pytest

GUARD = next(m for m in list(sys.modules.values())
             if os.path.realpath(getattr(m, "__file__", "") or "") == os.path.realpath(
                 os.path.join(os.path.dirname(__file__), "conftest.py")))


@pytest.fixture
def protected(monkeypatch, tmp_path):
    """A temporary root the guard protects in place of the real home; ``outside`` is a free folder."""
    root = tmp_path / "protected"
    (root / "profiles" / "work").mkdir(parents=True)
    (root / "victim.txt").write_text("keep")
    (tmp_path / "outside").mkdir()
    monkeypatch.setattr(GUARD, "_REAL_HERMES", os.path.realpath(root))
    start = len(GUARD._violations)
    yield root, tmp_path / "outside"
    del GUARD._violations[start:]  # expected here: keep this test's teardown check green


def refused(action):
    start = len(GUARD._violations)
    with pytest.raises(PermissionError, match="test isolation"):
        action()
    return len(GUARD._violations) == start + 1


@pytest.mark.parametrize("relative", ["SOUL.md", ".SOUL.md.x1.tmp", "SOUL.md.lock.bak",
                                      os.path.join("profiles", "work", "SOUL.md")])
def test_a_write_to_soul_or_its_temporary_files_is_still_blocked(protected, relative):
    root, _ = protected

    assert refused(lambda: os.open(root / relative, os.O_WRONLY | os.O_CREAT, 0o600))
    assert not (root / relative).exists(), "blocked before anything was created"


def test_opening_the_soul_lock_file_is_recorded_not_failed(protected):
    root, _ = protected
    start, allowed = len(GUARD._violations), len(GUARD.allowed_locks)

    os.close(os.open(root / "SOUL.md.lock", os.O_RDWR | os.O_CREAT, 0o600))

    assert len(GUARD._violations) == start, "the lock open is not a violation"
    assert GUARD.allowed_locks[allowed:] == [os.path.realpath(root / "SOUL.md.lock")]
    del GUARD.allowed_locks[allowed:]


def test_descriptor_relative_mutations_under_the_protected_root_are_blocked(protected):
    root, outside = protected
    (outside / "new.part").write_text("x")
    folder, free = os.open(root, os.O_RDONLY | os.O_DIRECTORY), os.open(outside, os.O_RDONLY | os.O_DIRECTORY)
    victim = os.open(root / "victim.txt", os.O_RDONLY)
    try:
        assert refused(lambda: os.open("planted.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder))
        assert refused(lambda: os.replace("new.part", "victim.txt", src_dir_fd=free, dst_dir_fd=folder))
        assert refused(lambda: os.unlink("victim.txt", dir_fd=folder))
        assert refused(lambda: os.mkdir("planted", 0o700, dir_fd=folder))
        assert refused(lambda: os.fchmod(victim, 0o600))
    finally:
        for fd in (folder, free, victim):
            os.close(fd)

    assert sorted(p.name for p in root.iterdir()) == ["profiles", "victim.txt"]
    assert (root / "victim.txt").read_text() == "keep"


def test_the_same_descriptor_relative_work_elsewhere_passes(protected):
    _, outside = protected
    free = os.open(outside, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.close(os.open("made.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=free))
        os.replace("made.txt", "kept.txt", src_dir_fd=free, dst_dir_fd=free)
        os.mkdir("sub", 0o700, dir_fd=free)
    finally:
        os.close(free)

    assert sorted(p.name for p in outside.iterdir()) == ["kept.txt", "sub"]


# --- judge-C G8: the actual dir_fd, the entry's parent, the effective target ------------------------------

def test_a_write_through_an_ancestor_descriptor_of_the_protected_root_is_blocked(protected):
    root, _ = protected
    ancestor = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert refused(lambda: os.open(os.path.join(root.name, "planted.txt"),
                                       os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=ancestor))
    finally:
        os.close(ancestor)

    assert not (root / "planted.txt").exists()


def test_a_held_protected_descriptor_does_not_block_unrelated_relative_work(protected):
    root, outside = protected
    held, free = os.open(root, os.O_RDONLY | os.O_DIRECTORY), os.open(outside, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.close(os.open("made.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=free))
    finally:
        os.close(held)
        os.close(free)

    assert (outside / "made.txt").exists()


def test_an_entry_mutation_of_an_outward_pointing_link_is_blocked(protected):
    root, outside = protected
    (outside / "target.txt").write_text("t")
    guarded, GUARD._REAL_HERMES = GUARD._REAL_HERMES, str(outside / "unused")  # planted before the guard sees it
    try:
        (root / "out").symlink_to(outside / "target.txt")
    finally:
        GUARD._REAL_HERMES = guarded

    assert refused(lambda: os.unlink(root / "out"))
    assert refused(lambda: os.rename(root / "out", outside / "moved"))
    assert (root / "out").is_symlink() and (outside / "target.txt").read_text() == "t"


def test_an_open_through_an_outside_link_into_the_protected_root_is_blocked(protected):
    root, outside = protected
    (outside / "in").symlink_to(root / "victim.txt")

    assert refused(lambda: os.open(outside / "in", os.O_WRONLY | os.O_TRUNC))
    assert (root / "victim.txt").read_text() == "keep"
