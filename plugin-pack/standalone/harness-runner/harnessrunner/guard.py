"""Denials (REQ-011, REQ-012, REQ-013; design D-06, SPIKE.md § permission mode).

A step runs as the user, with the user's HOME, git config, credentials and SSH agent, like a normal Claude Code
session (AGR-023). The guards are against accidents: a Claude step runs with `--permission-mode bypassPermissions`
and deny rules in `--settings` (SPIKE.md: deny rules hold in that mode) for push, destructive git, edits of
protected paths and reads of secret files; a reviewer keeps Bash and has the write tools denied too (AGR-026). Codex
gets its `-s` sandbox from its adapter (`read-only` for a reviewer), Pi `--tools` plus its guard extension
`guard/pi-guard.ts` and the rules file it reads. Inside a step git rewrites every push URL, the push URL of every
named remote included, to one that cannot exist (so `--no-verify` does not help), and the `backstop` compares refs and
protected paths after the step; merges and rebases on the task branch are allowed (AGR-035), and a step that moved the
default branch fails there.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import stat
import subprocess
from pathlib import Path

from . import _yaml as yaml
from . import hostgit
from .adapters.pi import GROUPS as PI_GROUPS
from .profiles import executable


logger = logging.getLogger(__name__)
SECRETS = (".env*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc", "credentials*.json")
# merge and rebase are a writer's own on its task branch (AGR-035): the backstop fails a step that moved the default
# branch, rewrote another branch or dropped commits from the task branch
COMMANDS = ("git push", "git reset --hard", "git clean", "git branch -D", "git filter-branch", "git update-ref")
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
# a read-only step gets only the uc bridge's MCP tools: a user's MCP server may write (AGR-026); a writer gets all
PI_TOOLS = ("read", "grep", "find", "ls", "bash", "mcp__uc__*")
PI_WRITE_TOOLS = ("mcp__*", "edit", "write")
PI_GUARD = Path(__file__).resolve().with_name("guard") / "pi-guard.ts"  # loaded with --extension
PI_GUARD_FLAG = "hr-guard-rules"  # the flag pi-guard.ts registers: its rules file
PUSH_BLOCK = "/dev/null/harness-runner-push-refused/"  # a path under a file: no repository can be there
PUSH_PREFIXES = ("",)  # an empty pushInsteadOf prefix matches every URL: scp-like, local and relative paths too
# what decides which config files the child's git reads (its HOME, XDG and GIT_CONFIG_* overrides)
CONFIG_SCOPE = ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")

REMOTE_KEYS = r"^remote\..+\.(url|pushurl)$"
READ_KEYS = ("-z", "--name-only", "--get-regexp", REMOTE_KEYS)
GLOB = re.compile(r"[*?\[\\]")  # wildmatch specials in an includeIf.gitdir pattern
GIT_FLOOR = (2, 46)  # an empty remote.<name>.pushurl clears the configured ones only from git 2.46 on
GIT_VERSION = re.compile(r"git version (\d+)\.(\d+)[\w.]*")

POLICY_LIMIT = 1 << 20  # bytes of pipeline.yaml


class PolicyError(ValueError):
    """The bank's pipeline.yaml cannot say what is protected: the step must not start."""


def protected_paths(mb_path: Path) -> tuple[str, ...]:
    """Secrets files plus `protected_paths` of the bank's pipeline.yaml. No file (or no key) keeps the defaults;
    a file that is not a regular file (a FIFO, a broken link), cannot be read, decoded or parsed, or a
    `protected_paths` that is not a list of strings (also false, 0, {}, '' or null), raises PolicyError, so a broken
    policy never silently drops a protection."""
    path = Path(mb_path) / "pipeline.yaml"
    fix = "; fix: correct protected_paths in %s" % path
    try:
        data = yaml.safe_load(_read_policy(path))
    except FileNotFoundError:
        return SECRETS
    except OSError as exc:
        raise PolicyError("%s cannot be read (%s)%s" % (path, exc.strerror or type(exc).__name__, fix)) from exc
    except UnicodeDecodeError as exc:
        raise PolicyError("%s is not UTF-8 text%s" % (path, fix)) from exc
    except (yaml.YAMLError, ValueError) as exc:  # a value YAML cannot build (a 30 February) is no policy either
        raise PolicyError("%s is not valid YAML%s" % (path, fix)) from exc
    data = {} if data is None else data
    if not isinstance(data, dict):
        raise PolicyError("%s is not a mapping%s" % (path, fix))
    listed = data.get("protected_paths", [])
    if not isinstance(listed, list) or not all(isinstance(p, str) for p in listed):
        raise PolicyError("%s: protected_paths must be a list of path patterns%s" % (path, fix))
    return tuple(dict.fromkeys([*SECRETS, *listed]))


def _read_policy(path: Path) -> str:
    """The policy text; FileNotFoundError only when there is no entry at all. A dangling link, a FIFO, a device
    or a directory is an OSError: opened without blocking and checked on the descriptor before any read."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        raise
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise OSError(0, "a broken link") from exc
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(0, "not a regular file")
        data = fh.read(POLICY_LIMIT + 1)
        if len(data) > POLICY_LIMIT:  # a cut policy could drop a protection: refused, never read in part
            raise OSError(0, "larger than %d bytes" % POLICY_LIMIT)
        return data.decode("utf-8")


def native_args(harness: str, read_only: bool, protected: tuple[str, ...], workdir: Path) -> tuple[str, ...]:
    """The harness's own denial flags; Codex gets its sandbox from the adapter (`-s` / `sandbox_mode`)."""
    if harness == "claude-code":
        deny = ["Bash(%s:*)" % command for command in COMMANDS]
        deny += ["%s(%s)" % (tool, path) for path in protected for tool in ("Edit", "Write")]
        deny += ["Read(%s)" % path for path in SECRETS]
        deny += WRITE_TOOLS if read_only else ()  # a reviewer keeps Bash: it runs git and the tests (AGR-026)
        settings = _write(workdir / "guard-settings.json", {"permissions": {"deny": deny}})
        return ("--permission-mode", "bypassPermissions", "--settings", str(settings))
    if harness == "pi":  # pi-guard.ts blocks a tool_call against these rules, and every call when it cannot read them
        groups = workdir / PI_GROUPS  # pi-guard.ts appends each bash shell's pgid; an earlier run's are not ours now
        groups.unlink(missing_ok=True)
        rules = _write(workdir / "guard-rules.json", {"commands": list(COMMANDS), "protected": list(protected),
                                                      "secrets": list(SECRETS), "read_only": read_only,
                                                      "groups": str(groups)})
        return ("--tools", ",".join(PI_TOOLS if read_only else (*PI_TOOLS, *PI_WRITE_TOOLS)),
                "--extension", str(PI_GUARD), "--" + PI_GUARD_FLAG, str(rules))
    return ()


def lock_down(env: dict[str, str], cwd: Path, workdir: Path) -> dict[str, str]:
    """Rewrite every push URL to PUSH_BLOCK inside the step; fetch, credentials and the commit identity stay the
    user's. git skips pushInsteadOf for a remote with an explicit `pushurl` and takes the longest matching
    pushInsteadOf (the first defined on a tie, so a user's rule beats ours), so every named remote the child git reads
    gets an empty pushurl (it clears the configured ones) and then PUSH_BLOCK as its only push URL; its fetch URL is
    untouched. The repositories are `cwd`'s, its outermost superproject's and all its checked-out submodules', so a
    push from inside a submodule is blocked too. Each repository's pairs go in a file under `workdir` included only
    in that repository's git dir (`includeIf.gitdir`), so a remote one repository has never shows up as a phantom
    remote in another (`git fetch --all` keeps working); the remotes of the global and system files (every
    repository has those) and, for a `cwd` outside git, all its remotes are set unscoped. The entries go after any
    GIT_CONFIG_COUNT entries the env already has, so they win. GitError when the remotes cannot all be read."""
    try:
        count = max(int(env.get("GIT_CONFIG_COUNT") or 0), 0)
    except ValueError:
        count = 0
    scoped, unscoped = _step_remotes(env, cwd)
    entries = [*(("url.%s.pushInsteadOf" % PUSH_BLOCK, p) for p in PUSH_PREFIXES),
               *(("remote.%s.pushurl" % name, value) for name in unscoped for value in ("", PUSH_BLOCK))]
    for n, (gitdir, names) in enumerate(scoped.items()):
        path = workdir / ("push-block-%d.gitconfig" % n)
        _write_text(path, "".join('[remote "%s"]\n\tpushurl =\n\tpushurl = %s\n' % (_subsection(name), PUSH_BLOCK)
                                  for name in names))
        entries.append(("includeIf.gitdir:%s.path" % GLOB.sub(r"\\\g<0>", gitdir), str(path)))
    for n, (key, value) in enumerate(entries, count):
        env["GIT_CONFIG_KEY_%d" % n], env["GIT_CONFIG_VALUE_%d" % n] = key, value
    env["GIT_CONFIG_COUNT"] = str(count + len(entries))
    return env


def git_floor(env: dict[str, str], cwd: Path) -> str | None:
    """Why the step may not start, or None: the git on the step's PATH and the host git must be GIT_FLOOR or newer
    (an older one keeps a remote's configured pushurl next to the block); one that does not say its version is
    refused too. The PATH git is asked from `cwd` with the step's env, so a per-directory shim (mise, asdf) answers
    for the version the step will run."""
    step_git = executable("git", env)
    runs = {step_git: (env, cwd)} if step_git else {}
    if hostgit.HOST_GIT:
        runs.setdefault(hostgit.HOST_GIT, (hostgit.clean_env(), None))
    for binary, (run_env, run_cwd) in runs.items():
        try:
            out = subprocess.run([binary, "--version"], env=run_env, cwd=run_cwd, capture_output=True, text=True,
                                 timeout=hostgit.TIMEOUT, stdin=subprocess.DEVNULL).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        found = GIT_VERSION.search(out)
        if found is None or (int(found[1]), int(found[2])) < GIT_FLOOR:
            return ("harness step not started: %s is %s, the push block needs git >= %d.%d; fix: upgrade git or "
                    "put a newer one first on PATH" % (binary, found[0] if found else "of no known version",
                                                       *GIT_FLOOR))
    return None


def _step_remotes(env: dict[str, str], cwd: Path) -> tuple[dict[str, list[str]], list[str]]:
    """The remote names of every repository a step in `cwd` can push from, by absolute git dir, and the ones to set
    unscoped: all of `cwd`'s when it is outside git, else those of the global and system files."""
    found = _git_lines(env, cwd, "rev-parse", "--absolute-git-dir", "--is-inside-work-tree")
    if found is None:
        return {}, _names(_config_keys(env, cwd, "config", *READ_KEYS))
    scoped: dict[str, list[str]] = {}
    _add(scoped, found[0], _config_keys(env, cwd, "config", *READ_KEYS))
    top = cwd
    while (parent := hostgit.git(top, "rev-parse", "--show-superproject-working-tree")):
        top = Path(parent)
    if top != cwd:
        found = _git_lines(env, top, "rev-parse", "--absolute-git-dir", "--is-inside-work-tree")
        if found is None:
            raise hostgit.GitError("%s is a superproject git cannot read" % top)
        _add(scoped, found[0], _config_keys(env, top, "config", *READ_KEYS))
    if found[1] == "true":
        gitdir, git_bin = None, shlex.quote(hostgit.HOST_GIT or "git")
        # each submodule prints its git dir, then its keys; an absolute path is never a `remote.` key
        inner = ("d=$(%s rev-parse --absolute-git-dir) && printf '%%s\\0' \"$d\" && "
                 "{ %s --no-pager config -z --name-only --get-regexp %s; [ $? -le 1 ]; }"
                 % (git_bin, git_bin, shlex.quote(REMOTE_KEYS)))
        for item in _config_keys(env, top, "submodule", "--quiet", "foreach", "--recursive", inner, walk=True):
            if item.startswith("/"):
                gitdir = item
                scoped.setdefault(gitdir, [])
            elif gitdir is not None:
                _add(scoped, gitdir, [item])
    unscoped = [*_config_keys(env, cwd, "config", "--global", *READ_KEYS),
                *_config_keys(env, cwd, "config", "--system", *READ_KEYS)]
    return scoped, _names(unscoped)


def _add(scoped: dict[str, list[str]], gitdir: str, keys: list[str]) -> None:
    names = scoped.setdefault(gitdir, [])
    names.extend(name for name in _names(keys) if name not in names)


def _names(keys: list[str]) -> list[str]:
    """`remote.<name>.url` / `.pushurl` keys to their remote names, in order and once each."""
    return list(dict.fromkeys(key[len("remote."):].rpartition(".")[0] for key in keys))


def _subsection(name: str) -> str:
    return name.replace("\\", "\\\\").replace('"', '\\"')


def _git_lines(env: dict[str, str], cwd: Path, *args: str) -> list[str] | None:
    """The output lines of git `args` in `cwd`; None when `cwd` is in no repository; GitError on any other failure."""
    proc = _run_git(env, cwd, args)
    if proc.returncode == 0:
        return proc.stdout.splitlines()
    if "not a git repository" in proc.stderr:
        return None
    raise hostgit.GitError("git %s in %s failed: %s" % (args[0], cwd, proc.stderr.strip()[-300:]))


def _config_keys(env: dict[str, str], cwd: Path, *args: str, walk: bool = False) -> list[str]:
    """The NUL-separated items git `args` prints as a git with `env` sees its config (system, global and local
    scope, includes followed). Exit 1 of `git config` is "no key"; any other failure, and any failure of a
    submodule `walk`, is a GitError: a remote left unread would keep its push URL."""
    proc = _run_git(env, cwd, args)
    if proc.returncode == 0 or (proc.returncode == 1 and not walk):
        return [key for key in proc.stdout.split("\0") if key]
    raise hostgit.GitError("git %s in %s failed: %s" % (args[0], cwd, proc.stderr.strip()[-300:]))


def _run_git(env: dict[str, str], cwd: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess:
    if hostgit.HOST_GIT is None:
        raise hostgit.GitError("no git on %s" % hostgit.TRUSTED_PATH)
    run_env = {k: v for k, v in hostgit.clean_env().items() if k not in ("HOME", "GIT_CONFIG_NOSYSTEM")}
    run_env.update((k, env[k]) for k in CONFIG_SCOPE if k in env)
    try:
        return subprocess.run([hostgit.HOST_GIT, "--no-pager", *args], cwd=cwd, env=run_env, capture_output=True,
                              text=True, timeout=hostgit.TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise hostgit.GitError("git %s in %s: %s" % (args[0], cwd, type(exc).__name__)) from exc


def _write_text(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


def _write(path: Path, data: dict) -> Path:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    return path
