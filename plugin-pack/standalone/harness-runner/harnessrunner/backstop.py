"""The git backstop (REQ-012, REQ-013; design D-06): the refs and protected paths before and after a step.

`before` takes the snapshot, then installs a pre-push hook that refuses every push made inside a step;
`violations` compares the tree with it afterwards. A writer's remote-tracking refs are its own business: a fetch is
harmless and a push is refused anyway; so is a rebase or merge of its task branch (AGR-035), short of dropping commits
from its end. The branches checked out in other worktrees are those worktrees' business. The
backstop only reads and reports; it never pushes, resets or rewrites anything itself.
"""

from __future__ import annotations

import fnmatch
import hashlib
import itertools
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .hostgit import MAIN, git, in_work_tree

logger = logging.getLogger(__name__)
STEP_ENV = "HERMES_HARNESS_STEP"  # set in every harness env; the hook refuses pushes while it is set
HOOK_MARK = "# harness-runner pre-push guard"
CHAINED = "pre-push.harness-chained"  # a user's own pre-push hook, still run outside steps
HOOK = """#!/bin/sh
%s: pushes made inside a harness step are refused (REQ-012)
if [ -n "$%s" ]; then
  echo "harness-runner: push refused inside harness step $%s" >&2
  exit 1
fi
chained="$(dirname "$0")/%s"
if [ -x "$chained" ]; then exec "$chained" "$@"; fi
exit 0
""" % (HOOK_MARK, STEP_ENV, STEP_ENV, CHAINED)


@dataclass(frozen=True)
class Snapshot:
    cwd: Path
    read_only: bool
    protected: tuple[str, ...]
    refs: dict[str, str] | None  # None outside git
    files: dict[str, tuple[int, int]]  # relative path -> (size, mtime_ns)
    hashes: dict[str, str]  # protected paths -> sha256
    mains: frozenset[str] = frozenset(MAIN)  # main, master and the remote's default branch, by full ref name
    foreign: frozenset[str] = frozenset()  # branches checked out in the other worktrees (never one of `mains`)


def before(cwd: Path, read_only: bool, protected: tuple[str, ...]) -> Snapshot:
    """Take the pre-step snapshot, then install the pre-push hook (in a git tree)."""
    refs, files = _refs(cwd), tree_files(cwd)
    snap = Snapshot(cwd, read_only, protected, refs, files, _hashes(cwd, files, protected))
    if refs is not None:
        mains = _mains(cwd)
        snap = Snapshot(cwd, read_only, protected, refs, files, snap.hashes, mains,
                        frozenset(b for b in _worktrees(cwd).values() if b) - mains)
        install_hook(cwd)
    return snap


def violations(snap: Snapshot) -> list[str]:
    """What the step changed that it must not have; empty when the step kept to its rights."""
    files = tree_files(snap.cwd)
    hashes = _hashes(snap.cwd, files, snap.protected)
    found = ["protected path %s changed" % p for p in sorted(set(hashes) | set(snap.hashes))
             if hashes.get(p) != snap.hashes.get(p)]
    if snap.read_only:
        found += ["read-only step changed %s" % p for p in sorted(set(files) | set(snap.files))
                  if files.get(p) != snap.files.get(p) and p not in hashes and p not in snap.hashes]
    if snap.refs is not None:
        skip = snap.foreign
        found += _ref_violations(snap, {k: v for k, v in (_refs(snap.cwd) or {}).items() if k not in skip}, skip)
    return found


def install_hook(cwd: Path) -> None:
    hooks = Path(git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "hooks") or cwd / ".git/hooks")
    top, git_dir = (git(cwd, "rev-parse", "--path-format=absolute", flag) for flag in ("--show-toplevel",
                                                                                         "--git-common-dir"))
    if top and git_dir and hooks.resolve().is_relative_to(Path(top).resolve()) \
            and not hooks.resolve().is_relative_to(Path(git_dir).resolve()):
        # the user's tracked hooks: never written; the native denials and the ref backstop still apply
        logger.warning("harness-runner: core.hooksPath %s is inside the work tree; the pre-push guard is not "
                       "installed there", hooks)
        return
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-push"
    if hook.is_file() and HOOK_MARK in hook.read_text(errors="replace"):
        return
    if hook.exists():  # the user's own hook: kept and still run for pushes outside a step
        chained = hooks / CHAINED
        if chained.exists():  # a new hook replaced the guard: it is the one to chain now; the older one is kept
            kept = next(hooks / ("%s.%d" % (CHAINED, n)) for n in itertools.count(1)
                        if not (hooks / ("%s.%d" % (CHAINED, n))).exists())
            chained.rename(kept)
            logger.warning("harness-runner: a new pre-push hook in %s replaced the guard; it is chained now and "
                           "the previous one is kept as %s", hooks, kept.name)
        hook.rename(chained)
    hook.write_text(HOOK)
    hook.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def _ref_violations(snap: Snapshot, after: dict[str, str], skip: frozenset[str]) -> list[str]:
    out = []
    task = (snap.refs.get("HEAD") or "").split(" ")[0]  # the branch checked out when the step started
    elsewhere: set | None = None  # branches checked out in the other worktrees now, read only when needed
    for ref in sorted((set(snap.refs) - skip) | set(after)):
        old, new = snap.refs.get(ref), after.get(ref)
        if old == new:
            continue
        if snap.read_only:
            out.append("read-only step changed %s" % ref)
        elif ref in snap.mains:
            out.append("%s moved (merges into main and the default branch are denied)" % ref)
        elif ref == "HEAD" or old is None or ref.startswith("refs/remotes/"):
            continue  # switching branches, new branches, tags and fetches are a writer's own business
        elif new is None:
            out.append("%s was deleted" % ref)
        elif ref == task and ref.startswith("refs/heads/"):
            if _ancestor(snap.cwd, new, old):  # a rebase or merge is the writer's (AGR-035); dropped commits are not
                out.append("%s was rewritten (%s -> %s): commits dropped" % (ref, old[:12], new[:12]))
        elif ref.startswith("refs/tags/") or (ref.startswith("refs/heads/") and not _ancestor(snap.cwd, old, new)):
            out.append("%s was rewritten (%s -> %s)" % (ref, old[:12], new[:12]))
        elif ref.startswith("refs/heads/"):  # a branch the step did not start on: not the writer's to move
            elsewhere = set(_worktrees(snap.cwd).values()) if elsewhere is None else elsewhere
            if ref not in elsewhere:  # one checked out in another worktree is that worktree's commit
                out.append("%s moved: only the task branch may change" % ref)
    return out


def _ancestor(cwd: Path, old: str, new: str) -> bool:
    return git(cwd, "merge-base", "--is-ancestor", old, new) is not None


def _refs(cwd: Path) -> dict[str, str] | None:
    if not in_work_tree(cwd):
        return None
    listing = git(cwd, "for-each-ref", "--format=%(refname) %(objectname)") or ""
    refs = dict(line.split(" ", 1) for line in listing.splitlines() if " " in line)
    head = git(cwd, "rev-parse", "-q", "--verify", "HEAD")
    if head:
        refs["HEAD"] = "%s %s" % (git(cwd, "symbolic-ref", "-q", "HEAD") or "detached", head)
    return refs


def _mains(cwd: Path) -> frozenset[str]:
    """main, master and each remote's default branch (`<remote>/HEAD`'s target, nested names kept: release/x)."""
    listing = git(cwd, "for-each-ref", "--format=%(refname) %(symref)", "refs/remotes/") or ""
    defaults = set()
    for line in listing.splitlines():
        name, _, target = line.partition(" ")
        prefix = name.removesuffix("HEAD")
        if name.endswith("/HEAD") and target.startswith(prefix):
            defaults.add("refs/heads/" + target[len(prefix):])
    return frozenset({*MAIN, *defaults})


def _worktrees(cwd: Path) -> dict[str, str | None]:
    """The other worktrees of a shared ref store (path -> checked-out branch): their commits are those worktrees'
    own business (an executor next to a reviewer), so a step is not judged by them; never a branch of `_mains`:
    a step that moves one is always caught, wherever it is checked out."""
    top = git(cwd, "rev-parse", "--path-format=absolute", "--show-toplevel")
    out: dict[str, str | None] = {}
    path = None
    for line in (git(cwd, "worktree", "list", "--porcelain") or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            path = value if top and Path(value).resolve() != Path(top).resolve() else None
            if path:
                out[path] = None
        elif key == "branch" and path:
            out[path] = value
    return out


def tree_files(cwd: Path) -> dict[str, tuple[int, int]]:
    # ponytail: one stat walk of the tree per snapshot (`.git` skipped); a huge tree makes it slow — upgrade
    # to `git status` plus hashes of the protected matches if steps over big trees show up in the ledger.
    out = {}
    for root, dirs, names in os.walk(cwd):  # never follows a directory link: it is recorded like a file
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in [*names, *(d for d in dirs if os.path.islink(os.path.join(root, d)))]:
            path = os.path.join(root, name)
            try:
                info = os.lstat(path)
            except OSError:
                continue
            out[os.path.relpath(path, cwd)] = (info.st_size, info.st_mtime_ns)
    return out


def matches(rel: str, patterns: tuple[str, ...]) -> bool:
    """gitignore-like: a pattern without a slash matches the file name at any depth."""
    return any(fnmatch.fnmatch(rel, p) or ("/" not in p and fnmatch.fnmatch(os.path.basename(rel), p))
               for p in patterns)


def _hashes(cwd: Path, files: dict, patterns: tuple[str, ...]) -> dict[str, str]:
    return {rel: _digest(cwd / rel) for rel in files if matches(rel, patterns)}


def _digest(path: Path) -> str:
    """A regular file's sha256; a symlink is its target, a FIFO, socket or device its identity (never opened)."""
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            return "link:" + os.readlink(path)
        if not stat.S_ISREG(info.st_mode):  # its identity too: a replacement of the same type is a change
            return "special:%o:%d:%d:%d" % (stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino, info.st_rdev)
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while chunk := fh.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return "unreadable"
