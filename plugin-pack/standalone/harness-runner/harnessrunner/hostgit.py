"""The runner's own git (REQ-011 … REQ-013): the host git by its absolute path, in a clean env, failing closed; and
the reviewer's view of the changes.

A git that could not run is a GitError, never "outside git": a check that needed it proves nothing. A reviewer gets
the branch's changes in its prompt (`review_prompt`), secret files left out; it can also run git and the tests itself.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .profiles import executable

TRUSTED_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
HOST_GIT = executable("git", {"PATH": TRUSTED_PATH})  # never a git a step's PATH or cwd could plant
MAIN = ("refs/heads/main", "refs/heads/master")
REVIEW_BASES = ("refs/remotes/origin/HEAD", *MAIN)  # the first that exists is what the branch is reviewed against
REVIEW_DIFF = ("diff", "--no-color", "--no-textconv", "--no-ext-diff", "--ignore-submodules=all", "--no-relative",
               "--src-prefix=a/", "--dst-prefix=b/")
REVIEW_LIMIT = 200_000  # characters of status plus diff in a reviewer prompt
TIMEOUT = 30


class GitError(RuntimeError):
    """The runner's git could not run (no host git, an OSError, a timeout): a check that
    needed it proves nothing, so the step fails."""


def clean_env() -> dict[str, str]:
    """No GIT_* override, pager, editor or askpass of the caller; system config off."""
    return {"PATH": TRUSTED_PATH, "HOME": os.environ.get("HOME") or "/nonexistent", "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}


def git(cwd: Path, *args: str, raw: bool = False) -> str | None:
    """git's stdout (stripped unless `raw`), or None when git ran and failed; GitError when it could not run."""
    proc = _run(cwd, args)
    if proc.returncode != 0:
        return None
    return proc.stdout if raw else proc.stdout.strip()


def in_work_tree(cwd: Path) -> bool:
    """False only when git says `cwd` is not in a repository; any other failure (a broken config) is a GitError:
    taking it for "outside git" would skip every ref check of the step."""
    proc = _run(cwd, ("rev-parse", "--is-inside-work-tree"))
    if proc.returncode == 0:
        return proc.stdout.strip() == "true"
    if "not a git repository" in proc.stderr:
        return False
    raise GitError("git rev-parse in %s failed: %s" % (cwd, proc.stderr.strip()[-300:]))


def _run(cwd: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess:
    if HOST_GIT is None:
        raise GitError("no git on %s" % TRUSTED_PATH)
    try:
        return subprocess.run([HOST_GIT, "--no-pager", *args], cwd=cwd, env=clean_env(),
                              capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError("git %s in %s: %s" % (args[0] if args else "", cwd, type(exc).__name__)) from exc


def review_prompt(cwd: Path, prompt: str, hidden: tuple[str, ...]) -> str:
    """`prompt` plus the changes under review: `git status` and the diff of the work tree against the merge-base of
    HEAD and the first of REVIEW_BASES (HEAD when none), without the paths matching `hidden` (secret files)."""
    if git(cwd, "rev-parse", "--is-inside-work-tree") != "true":
        return prompt
    base, against = git(cwd, "rev-parse", "-q", "--verify", "HEAD"), "HEAD"
    for ref in REVIEW_BASES:
        found = git(cwd, "merge-base", "HEAD", ref) if base else None
        if found:
            base, against = found, "the merge-base of HEAD and %s" % ref
            break
    paths = ["--", ".", *(":(exclude)%s" % p for pattern in hidden for p in (pattern, "*/" + pattern))]
    status = git(cwd, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=all", *paths,
                 raw=True) or ""
    diff = (git(cwd, *REVIEW_DIFF, base, *paths, raw=True) or "") if base else ""
    body = "### git status --porcelain=v1\n%s\n### git diff %s\n%s" % (status, base or "(no commits)", diff)
    if len(body) > REVIEW_LIMIT:
        body = body[:REVIEW_LIMIT] + "\n[truncated: %d more characters; read the files]" % (len(body) - REVIEW_LIMIT)
    return ("%s\n\n## Changes under review\nRead by the runner's git against %s (untracked files are listed; secret "
            "files are left out; you may run git and the tests, but do not change files).\n\n%s" % (prompt, against, body))
