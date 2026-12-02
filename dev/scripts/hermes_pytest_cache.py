"""Pinned pytest cache behind scripts/hermes-pytest.sh; started by the runtime interpreter with -I.

    python -I hermes_pytest_cache.py <cache> <requirements> -- <interpreter> -I <runner> [runner args...]
    python -I hermes_pytest_cache.py --probe <generation> <pytest version>       (the readiness probe)

<cache> (absolute) is a symlink to a generation: an install dir <cache>.XXXXXX beside it that
`pip --target` filled from the hash-locked <requirements>, holding GENERATION_DIGEST (the sha256 of
that whole file). A published generation is never modified, moved or deleted, so a runner keeps the
one it was given for its whole life, whatever later happens to the link. <cache> may also be a
generation itself (a plain dir), used in place and read-only.

The cache is ready when it resolves strictly to a generation whose digest matches <requirements>
and the probe passes: in a fresh `<interpreter> -I` (the launch command's: the
runtime's, or $HERMES_PYTHON) the pinned pytest imports from the generation and runs one test through
its module entry (`-m pytest`, as the runner starts it) with all its built-in plugins, with
third-party plugin autoload and project configuration off.

A cache that is not ready is repaired under an exclusive flock(2) on <cache>.lock (released by the
kernel when its holder dies, so a killed run leaves no stale lock): recheck, install a new
generation, probe it, record the digest, then rename a fresh link over <cache> (atomic: readers
never see the link missing). Only an entry this runner may have made is ever replaced: none at all, or a
link to an absolute <cache>.* path beside <cache> (what the publish writes; its target may be gone).
Anything else at <cache> (a plain dir, a file, any other link) is refused untouched, before the lock.
Then the launch command is exec'd with `--first <generation>` for the runner.

SIGTERM/SIGINT/SIGHUP cancel a repair: the signal received is forwarded to pip (held back while pip
is being created, so pip is never orphaned), pip gets CANCEL_GRACE seconds and is then killed and
reaped, the unpublished generation is removed, and the exit code is 128 + signal. A signal the caller
ignores (nohup) stays ignored; the incoming dispositions are restored and the mask left as it came.
"""
import contextlib
import fcntl
import hashlib
import os
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile

PROG = "hermes-pytest.sh"
CANCEL_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
CANCEL_GRACE = 5  # seconds pip gets to exit after a forwarded cancellation, before it is killed
GENERATION_DIGEST = ".hermes-pytest-requirements.sha256"
USAGE = "usage: hermes_pytest_cache.py <cache> <requirements> -- <interpreter> -I <runner> [runner args...]"


class Failed(Exception):
    """A repair that cannot finish; the message goes to stderr."""


class Cancelled(BaseException):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


class Cancellation:
    """The first cancellation signal, raised as Cancelled where it lands, or on leaving `deferred()`."""

    def __init__(self):
        self.signum = None
        self._deferring = False
        self._incoming = {}

    def trap(self):
        for sig in CANCEL_SIGNALS:
            self._incoming[sig] = signal.getsignal(sig)
            if self._incoming[sig] != signal.SIG_IGN:
                signal.signal(sig, self._on_signal)

    def restore(self):
        for sig, handler in self._incoming.items():
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)

    def _on_signal(self, signum, _frame):
        if self.signum is not None:  # already cancelling: the cleanup runs once, uninterrupted
            return
        self.signum = signum
        if not self._deferring:
            raise Cancelled(signum)

    @contextlib.contextmanager
    def deferred(self):
        self._deferring = True
        try:
            yield
        finally:
            self._deferring = False
        if self.signum is not None:
            raise Cancelled(self.signum)


CANCEL = Cancellation()


def requirements_pin(requirements):
    """(pinned pytest version, sha256 of the whole requirements file)."""
    with open(requirements, "rb") as fh:
        data = fh.read()
    match = re.search(rb"^pytest==(\S+)", data, flags=re.M)
    if not match:
        raise Failed(f"{requirements} pins no pytest version")
    return match.group(1).decode(), hashlib.sha256(data).hexdigest()


def replaceable(cache):
    """True when *cache* is absent, or a link exactly as publish() writes one (its target may dangle)."""
    if not os.path.lexists(cache):
        return True
    if not os.path.islink(cache):
        return False
    target = os.readlink(cache)  # a relative link (bin/python3 -> python3.14) is never one of ours
    return (os.path.isabs(target) and os.path.dirname(target) == os.path.realpath(os.path.dirname(cache))
            and os.path.basename(target).startswith(os.path.basename(cache) + "."))


def refuse_foreign(cache):
    if not replaceable(cache):
        raise Failed(f"refusing to replace {cache}: it is not a pytest cache link made by this runner; "
                     "point HERMES_PYTEST_CACHE at another path, or remove it by hand")


def generation(cache):
    """The generation *cache* is (a plain dir) or names (a link) right now, resolved strictly; else None."""
    if not os.path.islink(cache):
        return os.path.realpath(cache) if os.path.isdir(cache) else None
    try:
        target = os.path.realpath(cache, strict=True)
    except OSError:  # dangling
        return None
    ours = (os.path.dirname(target) == os.path.realpath(os.path.dirname(cache))
            and os.path.basename(target).startswith(os.path.basename(cache) + "."))
    return target if ours and os.path.isdir(target) and not os.path.islink(target) else None


def recorded_digest(gen):
    try:
        with open(os.path.join(gen, GENERATION_DIGEST)) as fh:
            return fh.read().strip()
    except OSError:
        return None


def probe(gen, version):
    """Exit status 0 when the pinned pytest imports from *gen* and runs one test (runs in the probe child)."""
    sys.path.insert(0, gen)
    import pytest

    if pytest.__version__ != version or not os.path.realpath(pytest.__file__).startswith(gen + os.sep):
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "test_probe.py"), "w") as fh:
            fh.write("def test_probe():\n    pass\n")
        os.chdir(tmp)
        sys.argv = ["pytest", "-q", "--rootdir", tmp, "-c", os.devnull, "test_probe.py"]
        try:  # through pytest/__main__.py, the entry `-m pytest` needs
            runpy.run_module("pytest", run_name="__main__", alter_sys=True)
        except SystemExit as exc:
            return 0 if exc.code == 0 else 1
        return 1  # pytest/__main__.py always exits; returning means it is not pytest's entry


def probe_passes(python, gen, version):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    check = subprocess.run([python, "-I", os.path.abspath(__file__), "--probe", gen, version], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return check.returncode == 0


def ready(python, cache, version, digest):
    """The generation to launch from when the cache is ready, else None."""
    gen = generation(cache)
    if gen and recorded_digest(gen) == digest and probe_passes(python, gen, version):
        return gen
    return None


def stop(proc, signum):
    """Forward *signum* to *proc*, kill it if it is still running after CANCEL_GRACE seconds; always reap it."""
    with contextlib.suppress(ProcessLookupError):
        proc.send_signal(signum)
    try:
        proc.wait(timeout=CANCEL_GRACE)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def pip_install(python, requirements, target):
    pip = None
    try:
        with CANCEL.deferred():  # a cancellation waits until pip is recorded, so it can stop it
            pip = subprocess.Popen([python, "-I", "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                                    "--no-input", "--require-hashes", "--only-binary", ":all:", "--target", target,
                                    "-r", requirements], stdin=subprocess.DEVNULL, stdout=sys.stderr.fileno())
        code = pip.wait()
    except Cancelled as exc:
        if pip is not None:
            stop(pip, exc.signum)
        raise
    if code != 0:
        raise Failed(f"installing the hash-locked {requirements} failed (pip exit {code})")


def publish(cache, gen):
    """Point *cache* at *gen* with one rename(2) of a fresh link over it."""
    link = gen + ".link"
    os.symlink(gen, link)
    try:
        refuse_foreign(cache)  # rechecked under the lock: the entry may have changed while pip ran
        os.replace(link, cache)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(link)
        raise


def repair(python, cache, requirements, version, digest):
    refuse_foreign(cache)
    with open(cache + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        gen = ready(python, cache, version, digest)
        if gen:  # another run published while this one waited
            return gen
        staging = os.path.realpath(tempfile.mkdtemp(prefix=os.path.basename(cache) + ".",
                                                    dir=os.path.dirname(cache)))
        published = False
        try:
            pip_install(python, requirements, staging)
            if not probe_passes(python, staging, version):
                raise Failed(f"pytest {version} does not start from the fresh install {staging}")
            with open(os.path.join(staging, GENERATION_DIGEST), "w") as fh:
                fh.write(digest + "\n")
            with CANCEL.deferred():  # published, or not at all
                publish(cache, staging)
                published = True
        finally:
            if not published:
                shutil.rmtree(staging, ignore_errors=True)
        return staging


def main(argv):
    if argv[:1] == ["--probe"] and len(argv) == 3:
        return probe(argv[1], argv[2])
    if len(argv) < 6 or argv[2] != "--" or argv[4] != "-I":
        raise SystemExit(USAGE)
    cache, requirements, _, *launch = argv
    cache = os.path.abspath(cache)
    CANCEL.trap()
    try:
        version, digest = requirements_pin(requirements)
        gen = ready(launch[0], cache, version, digest)
        if not gen:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            gen = repair(launch[0], cache, requirements, version, digest)
        with CANCEL.deferred():  # a cancellation from here on ends the run before the exec
            CANCEL.restore()
    except (Failed, OSError) as exc:  # OSError: an unwritable cache dir, a missing requirements file
        print(f"{PROG}: {exc}", file=sys.stderr)
        return 1
    except Cancelled as exc:
        return 128 + exc.signum
    os.execvp(launch[0], [*launch[:3], "--first", gen, *launch[3:]])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
