"""Puts the Hermes checkout named by `hermes --print-runtime-command` on sys.path, and guards the real
~/.hermes: a test process that creates, modifies or removes anything under it fails (see `_audit`)."""
import ast
import atexit
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

import pytest

_CHECKOUT_RE = re.compile(r"sys\.path\.insert\(0,\s*('[^']*'|\"[^\"]*\")\)")


def _read_runtime():
    """({'python', 'checkout'}, None) for the live Hermes runtime, else (None, why not).

    Never raises: collection must go on without Hermes; only the tests that need it fail.
    """
    hermes = shutil.which("hermes")
    if hermes is None:
        return None, "`hermes` is not on PATH"
    try:  # the hermes found above: a bare name would let a broken one fall through to the next on PATH
        # bytes: decoding here would raise outside the guard below on output that is not UTF-8
        proc = subprocess.run([hermes, "--print-runtime-command"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:  # not executable, broken shebang, timeout
        return None, f"`hermes --print-runtime-command` could not run: {exc}"
    if proc.returncode != 0:
        why = proc.stderr.decode(errors="replace").strip()[-300:]
        return None, f"`hermes --print-runtime-command` exited {proc.returncode}: {why}"
    try:
        argv = json.loads(proc.stdout)  # bytes; not UTF-8 raises UnicodeDecodeError, a ValueError
        checkout = ast.literal_eval(_CHECKOUT_RE.search(argv[-1]).group(1))
        return {"python": os.path.realpath(argv[0]), "checkout": os.path.realpath(checkout)}, None
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, SyntaxError) as exc:
        return None, f"unreadable `hermes --print-runtime-command` output ({type(exc).__name__}: {exc})"


def _helper_dirs(root):
    """Folders under tests/ holding helper modules (sa_*, hr_*, cq_*, cm_*): importlib mode does not add them."""
    for d in sorted({p.parent for p in root.rglob("*.py")}):
        # never tests/ itself: its sub-folders would import as top-level packages and shadow the product ones
        if d != root and "fixtures" not in d.parts and "__pycache__" not in d.parts:
            yield str(d)


for _dir in _helper_dirs(__import__("pathlib").Path(__file__).resolve().parent):
    if _dir not in sys.path:
        sys.path.append(_dir)

_RUNTIME, _RUNTIME_PROBLEM = _read_runtime()
# Appended, not prepended: the checkout ships top-level `tests` and `utils` that must not
# shadow this repo's modules or installed packages.
if _RUNTIME and _RUNTIME["checkout"] not in [os.path.realpath(p) for p in sys.path if p]:
    sys.path.append(_RUNTIME["checkout"])


@pytest.fixture(scope="session")
def hermes_runtime():
    """{'python': realpath of the runtime interpreter, 'checkout': realpath of the Hermes checkout}."""
    if not _RUNTIME:
        pytest.fail(f"no Hermes runtime: {_RUNTIME_PROBLEM}", pytrace=False)
    return _RUNTIME


# --- Real ~/.hermes guard -------------------------------------------------------------------------
# Tests must use a temporary HERMES_HOME set in-process. An audit hook sees every write this process
# attempts under the real ~/.hermes, blocks it and records it; the test that made it fails at teardown
# and the session fails too. Writes from child processes are not seen by the hook, so the folders our
# plugins own there are also compared before and after the session. Bytecode caches are exempt: the
# Hermes runtime itself lives under ~/.hermes and Python may write its __pycache__. Opening the SOUL.md
# lock file is recorded in ``allowed_locks`` instead of failing (``_soul_lock``). Descriptor-relative work is
# resolved through the actual folder descriptor: the audit events carry it, and ``os.open`` (whose event does
# not) is checked at the API boundary. An entry mutation (create, remove, rename, link) is resolved through
# its parent folder, so a link inside the home is an entry of the home wherever it points; a write through
# a path (an open, a mode change) is resolved to its effective target.
_REAL_HERMES = os.path.realpath(os.path.expanduser("~/.hermes"))
_OWNED = ("keep-going", "codemode", os.path.join("cache", "recall-spill"), "workflows", "recall", "heartbeat", "soul")
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# event -> ((path argument, its dir_fd argument or None, entry: resolved through its parent), ...), as CPython
# raises them; a mode, owner or time change counts on its entry and on its effective target
_PATH_EVENTS = {"os.mkdir": ((0, 2, True),), "os.remove": ((0, 1, True),), "os.rmdir": ((0, 1, True),),
                "os.chmod": ((0, 2, True), (0, 2, False)), "os.chown": ((0, 3, True), (0, 3, False)),
                "os.utime": ((0, 3, True), (0, 3, False)), "os.truncate": ((0, None, False),),
                "os.rename": ((0, 2, True), (1, 3, True)), "os.link": ((0, 2, False), (1, 3, True)),
                "os.symlink": ((1, 2, True),), "shutil.rmtree": ((0, 1, True),), "sqlite3.connect": ((0, None, False),)}
_violations: list = []
allowed_locks: list = []  # SOUL.md lock files opened by this process: recorded, not failed (``_soul_lock``)
live_reads: list = []  # reads of the live config.yaml or plugins/ (``_live_set``): fail the test


def _fd_dir(fd):
    """The path an open descriptor refers to (a folder or a file), or None."""
    try:
        import fcntl
        return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))
    except (ImportError, AttributeError, OSError, ValueError):
        link = "/proc/self/fd/%d" % fd
        try:
            return os.readlink(link)
        except OSError:
            return None


def _protected(full) -> bool:
    return (full == _REAL_HERMES or full.startswith(_REAL_HERMES + os.sep)) and "__pycache__" not in full.split(os.sep)


def _real_hermes_path(path, dir_fd=None, entry=False):
    """The resolved path when ``path`` lies under the real ~/.hermes (bytecode caches excepted), else None.
    An integer ``path`` is a descriptor (``fchmod``, ``ftruncate``), resolved to what it refers to; an
    ``entry`` is resolved through its parent folder only (the link itself, not where it points)."""
    if isinstance(path, int) and not isinstance(path, bool):
        path, entry = _fd_dir(path), False
    if path is None:
        return None
    try:
        path = os.fsdecode(path)
    except TypeError:
        return None
    if path == ":memory:" or path.startswith("file:"):
        return None
    if not os.path.isabs(path) and isinstance(dir_fd, int):
        base = _fd_dir(dir_fd)
        if base is None:
            return None
        path = os.path.join(base, path)
    path = os.path.abspath(path)
    full = (os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)) if entry
            else os.path.realpath(path))
    return full if _protected(full) else None


def _under_real_hermes(path, dir_fd=None, entry=False) -> bool:
    return _real_hermes_path(path, dir_fd, entry) is not None


def _soul_lock(full) -> bool:
    """``~/.hermes/SOUL.md.lock`` or ``~/.hermes/profiles/<name>/SOUL.md.lock``: the memory-bank plugin's
    SOUL sync opens it from ``register``, which the frozen contract checks run against the real home
    (orchestrator decision, wave-1). SOUL.md itself and its temporary files stay blocked."""
    parts = os.path.relpath(full, _REAL_HERMES).split(os.sep)
    return parts == ["SOUL.md.lock"] or (len(parts) == 3 and parts[0] == "profiles" and parts[2] == "SOUL.md.lock")


def _live_set(path) -> bool:
    """``path`` is the real ``~/.hermes/config.yaml`` or lies in its ``plugins/`` folder: what a process reads
    to discover and load the live plugin set (the runtime under ``hermes-agent/`` is read freely)."""
    try:  # also the path as written: a live plugin folder may be a link out of the home (into a checkout)
        lexical = None if isinstance(path, int) else os.path.abspath(os.fsdecode(path))
    except TypeError:
        lexical = None
    for full in (_real_hermes_path(path), lexical):
        if full is not None and _protected(full):
            parts = os.path.relpath(full, _REAL_HERMES).split(os.sep)
            if parts == ["config.yaml"] or parts[0] == "plugins":
                return True
    return False


def _no_op(event, args) -> bool:
    """mkdir of an existing path and chmod to the mode a path already has change nothing (Hermes's
    ``ensure_hermes_home`` does both at import time, before any test can set a private home)."""
    try:
        full = _real_hermes_path(args[0], args[2] if len(args) > 2 else None)
        if event == "os.mkdir":
            return full is not None and os.path.lexists(full)
        if event == "os.chmod" and not isinstance(args[0], int):
            return full is not None and stat.S_IMODE(os.stat(full).st_mode) == args[1]
    except (OSError, TypeError, ValueError):
        return False
    return False


def _refuse(event, args):
    _violations.append("%s %r" % (event, args[:2]))
    raise PermissionError("test isolation: %s under the real %s (set HERMES_HOME in-process)" % (event, _REAL_HERMES))


def _write_open(path, flags, dir_fd=None) -> bool:
    """A write-mode open of ``path`` (relative to ``dir_fd``) under the home; the SOUL lock is recorded."""
    full = isinstance(flags, int) and flags & _WRITE_FLAGS and _real_hermes_path(path, dir_fd)
    if full and _soul_lock(full):
        allowed_locks.append(full)
        return False
    return bool(full)


def _audit(event, args):
    if event in ("open", "os.listdir", "os.scandir") and args and _live_set(args[0]):
        live_reads.append("%s %r" % (event, args[0]))
    if event == "open":  # no dir_fd in this event: a relative path is the cwd's (``os.open`` is checked below)
        hit = len(args) > 2 and _write_open(args[0], args[2])
    elif event in _PATH_EVENTS:
        hit = any(_under_real_hermes(args[i], args[d] if d is not None and d < len(args) else None, entry)
                  for i, d, entry in _PATH_EVENTS[event] if i < len(args))
    else:
        return
    if hit and not _no_op(event, args):
        _refuse(event, args)


_os_open = os.open


def _checked_os_open(path, flags, mode=0o777, *, dir_fd=None):
    """``os.open`` with its actual ``dir_fd`` checked, which its audit event does not carry."""
    if dir_fd is not None and _write_open(path, flags, dir_fd):
        _refuse("os.open", (path, flags))
    return _os_open(path, flags, mode, dir_fd=dir_fd)


sys.addaudithook(_audit)
os.open = _checked_os_open


def _owned_snapshot() -> dict:
    """{relative path: (size, mtime_ns, sha1)} of every file in the folders our plugins own in ~/.hermes."""
    found = {}
    for owned in _OWNED:
        for root, _dirs, files in os.walk(os.path.join(_REAL_HERMES, owned)):
            for name in files:
                full = os.path.join(root, name)
                try:
                    with open(full, "rb") as handle:
                        digest = hashlib.sha1(handle.read()).hexdigest()
                    st = os.stat(full)
                except OSError:
                    continue
                found[os.path.relpath(full, _REAL_HERMES)] = (st.st_size, st.st_mtime_ns, digest)
    return found


@pytest.fixture(scope="session", autouse=True)
def real_hermes_untouched():
    """Fails the session when this run created, changed or removed a file our plugins own in ~/.hermes, or
    read the live plugin set outside a test too (at collection, when module-level code runs)."""
    before = _owned_snapshot()
    yield
    after = _owned_snapshot()
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed and not _violations and not live_reads, "the run touched the real %s: %s; read its live " \
        "plugin set: %s" % (_REAL_HERMES, changed + _violations, live_reads)


def pytest_collection_finish(session):
    # a folder conftest may shadow the session guard, and --collect-only starts no fixture at all
    if live_reads or _violations:
        raise pytest.UsageError("collection touched the real %s: %s; read its live plugin set: %s" % (
            _REAL_HERMES, _violations, live_reads))


@pytest.fixture(autouse=True)
def _no_live_plugin_set():
    start = len(live_reads)
    yield
    assert len(live_reads) == start, "this test read the live plugin set of the real %s: %s" % (
        _REAL_HERMES, live_reads[start:])


# --- Private HERMES_HOME for every test -----------------------------------------------------------------
# The runner exports the real ~/.hermes as HERMES_HOME. A test that kept it discovered the live plugin set on
# the first hook Hermes fired (with subagents enabled live, its register opened the real kanban.db), and
# module-level code run at collection read it too (``hermes_cli.config`` scans the plugin manifests at
# import). The process therefore leaves the real home here, before any test module imports, and every test
# starts on its own empty home; a folder conftest or the test sets its own over it. The runner tests are
# the exception: they load nothing in-process and launch the runtime as a subprocess, which must see the
# real home, so they get the runner's value back.
_TESTS = os.path.dirname(os.path.realpath(__file__))
_RUNNER_TESTS = (os.path.join(_TESTS, "runtime") + os.sep, os.path.join(_TESTS, "test_hermes_runtime.py"))
_RUNNER_HERMES_HOME = os.environ.get("HERMES_HOME")
# a runtime subprocess launched from any test gets the runner's value from here (rt_support.clean_env,
# test_packaging.RUNNER_ENV): Hermes would give a borrowed temp home a dependency sync of its own
os.environ["_HERMES_TESTS_RUNNER_HOME"] = _RUNNER_HERMES_HOME or ""


def _collection_parent():
    # a Hermes-launched session exports TMPDIR=~/.hermes/cache/scratch, under the write guard
    # chosen lexically: gettempdir() probes its candidates with a write, which the guard would refuse there
    return "/tmp" if _protected(os.path.realpath(os.environ.get("TMPDIR") or "/tmp")) else None


_COLLECTION_HOME = tempfile.mkdtemp(prefix="hermes-tests-home-", dir=_collection_parent())
atexit.register(shutil.rmtree, _COLLECTION_HOME, True)
os.environ["HERMES_HOME"] = _COLLECTION_HOME


@pytest.fixture(autouse=True)
def _isolated_hermes_home(request, monkeypatch, tmp_path_factory):
    if os.path.realpath(str(request.node.path)).startswith(_RUNNER_TESTS):
        if _RUNNER_HERMES_HOME is None:
            monkeypatch.delenv("HERMES_HOME")
        else:
            monkeypatch.setenv("HERMES_HOME", _RUNNER_HERMES_HOME)
        return None
    home = tmp_path_factory.mktemp("hermes-home")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


@pytest.fixture(autouse=True)
def _no_write_to_real_hermes():
    start = len(_violations)
    yield
    assert len(_violations) == start, "this test wrote under the real %s: %s" % (_REAL_HERMES, _violations[start:])
