"""Descriptor-relative file work of the spill folder (Astra review rounds 1 and 2; used by ``spill``).

Every path below the trusted Hermes home is walked one component at a time from verified descriptors:
each folder is opened ``O_NOFOLLOW | O_DIRECTORY`` and must be a folder of this user's (the spill's own
folders also 0700); files are created ``O_EXCL | O_NOFOLLOW`` 0600 and renamed relative to their folder,
and read ``O_NONBLOCK | O_NOFOLLOW`` and accepted only as this user's regular file (a FIFO never blocks a
read). One result's body and failure tail are published as a unit: both or neither.
"""
from __future__ import annotations

import contextlib
import logging
import os
import stat
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC
_READ_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _CLOEXEC


def open_dir(name: str, parent_fd: int, *, create: bool, private: bool = True, lookup: bool = False) -> int:
    """The folder ``name`` under ``parent_fd``: never through a link, owned by this user (and 0700 when
    ``private``: made so, or for a ``lookup`` refused, so a read changes no mode). ``OSError`` otherwise
    (a link, a file, a foreign owner, an open spill folder on a lookup)."""
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent_fd)
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("%s is not a folder owned by this user" % name)
        if private and stat.S_IMODE(info.st_mode) != 0o700:
            if lookup:
                raise PermissionError("%s is not private (mode %o)" % (name, stat.S_IMODE(info.st_mode)))
            os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_root(root: Path, *, create: bool, lookup: bool = False) -> int:
    """``root`` (``<home>/<cache>/<spill>``) walked from its trusted anchor, the Hermes home two levels up:
    the cache folder must be this user's real folder (its mode is Hermes's), the spill root is private."""
    anchor = root.parent.parent
    if create:
        anchor.mkdir(parents=True, exist_ok=True)
    home = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        cache = open_dir(root.parent.name, home, create=create, private=False)
    finally:
        os.close(home)
    try:
        return open_dir(root.name, cache, create=create, lookup=lookup)
    finally:
        os.close(cache)


def _write_new(folder_fd: int, final: str, data: bytes) -> None:
    """``data`` into a new 0600 file created next to ``final`` and renamed onto it, relative to ``folder_fd``."""
    tmp = ".%s.part" % uuid.uuid4().hex
    fd = os.open(tmp, _NEW_FILE, 0o600, dir_fd=folder_fd)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, final, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=folder_fd)
        raise


def publish(folder_fd: int, files: list[tuple[str, bytes]]) -> None:
    """Every ``(name, data)`` of one result, or none of them: a failed write removes what it published."""
    done: list[str] = []
    try:
        for name, data in files:
            _write_new(folder_fd, name, data)
            done.append(name)
    except BaseException:
        for name in done:
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=folder_fd)
        raise


def read_regular(name: str, folder_fd: int, cap: int) -> bytes | None:
    """At most ``cap`` bytes of ``name`` when it is this user's regular file; None for anything else."""
    try:
        fd = os.open(name, _READ_FILE, dir_fd=folder_fd)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:  # closes the descriptor on every path below
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        return fh.read(cap)


def artifact(name: str) -> bool:
    return name.endswith(".txt") or (name.startswith(".") and name.endswith(".part"))


def owned_files(root_fd: int) -> list[tuple[float, int, str, str]]:
    """``(mtime, size, folder, name)`` of every spill artifact: a regular file of this user's, named like
    one, directly in a session folder that is a real folder of this user's. Links are never followed."""
    found = []
    for folder in os.listdir(root_fd):
        try:
            folder_fd = open_dir(folder, root_fd, create=False)
        except OSError:
            continue
        try:
            for name in os.listdir(folder_fd):
                info = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
                if artifact(name) and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                    found.append((info.st_mtime, info.st_size, folder, name))
        except OSError:
            pass
        finally:
            os.close(folder_fd)
    return found


def _artifacts(root_fd: int) -> list[tuple[float, int, str, list[str]]]:
    """``(newest mtime, size, folder, names)`` per artifact: a body and its sidecar share one stem."""
    groups: dict[tuple[str, str], list] = {}
    for mtime, size, folder, name in owned_files(root_fd):
        stem = name[:-len(".tail.txt")] if name.endswith(".tail.txt") else name[:-4] if name.endswith(".txt") else name
        group = groups.setdefault((folder, stem), [0.0, 0, folder, []])
        group[0], group[1] = max(group[0], mtime), group[1] + size
        group[3].append(name)
    return sorted(tuple(g) for g in groups.values())


def cleanup_fd(root_fd: int, root: Path, now: float, retention: float, cap: int,
               keep: frozenset = frozenset()) -> list[Path]:
    """Whole artifacts past ``retention`` seconds, then the oldest while over ``cap`` bytes; an artifact with
    a ``(folder, name)`` in ``keep`` (the result just published) is never removed."""
    entries = _artifacts(root_fd)
    total = sum(size for _, size, _, _ in entries)
    removed = []
    for mtime, size, folder, names in entries:
        if now - mtime <= retention and total <= cap:
            break
        if any((folder, name) in keep for name in names):
            continue
        try:
            folder_fd = os.open(folder, _DIR_FLAGS, dir_fd=root_fd)
        except OSError as exc:
            logger.warning("spill cleanup could not open %s: %s", folder, exc)
            continue
        try:
            for name in names:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=folder_fd)
                removed.append(root / folder / name)
        except OSError as exc:
            logger.warning("spill cleanup could not remove an artifact in %s: %s", folder, exc)
            continue
        finally:
            os.close(folder_fd)
        total -= size
    return removed
