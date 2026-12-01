"""Launcher behind scripts/hermes-python.sh; started by the runtime interpreter with -I.

    python -I hermes_runner.py [--first DIR] <runtime-json> <repo-root> (script.py | -m module) [args...]
    python -I hermes_runner.py --validate <runtime-json>

Runs the prelude of `hermes --print-runtime-command` (its -c code minus the terminal
runpy.run_module('hermes_cli.main', ...) call: environment cleanup, the Hermes checkout on sys.path,
`import hermes_bootstrap`, HERMES_HOME), then the user target. --first DIR (passed only by
scripts/hermes_pytest_cache.py: the verified pytest generation) is put first on sys.path; the repo
root and $HERMES_PYTHON_EXTRA_PATH (os.pathsep-separated) are appended. --validate checks the runtime
command and exits.

The bootstrap may re-execute the process in two ways, and both keep the launch inputs:
- a dependency switch (venv_sync.relaunch_command) re-runs this file with the sys.argv it saw. That
  argv is [this file, --payload-fd, N]: fd N is an unlinked file holding the launch inputs, inherited
  across exec. User arguments are therefore never visible to the bootstrap's argv sniffing
  (--help/--version, `pm repair`, `update`) and the relaunch command stays small whatever their size.
- a restore after an interrupted update re-execs sys.orig_argv, the original command line;
  $HERMES_PYTHON_EXTRA_PATH is removed from the environment only after the prelude, so it survives too.
The user argv is restored and fd N closed right before the target runs.
"""
import ast
import json
import os
import runpy
import sys
import tempfile

UNREADABLE = "hermes-python.sh: cannot read the Hermes runtime command from 'hermes --print-runtime-command'"
SOURCE = "<hermes --print-runtime-command>"
ENTRY_MODULE = "hermes_cli.main"
RUNPY_ENTRIES = ("run_module", "run_path")


def _runpy_call(node):
    """Name of the runpy entry function *node* calls (runpy.run_module / runpy.run_path), else None."""
    func = node.func if isinstance(node, ast.Call) else None
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "runpy":
        return func.attr if func.attr in RUNPY_ENTRIES else None
    return None


def _is_hermes_entry(node):
    """`runpy.run_module('hermes_cli.main', ...)` as a bare expression statement."""
    call = node.value if isinstance(node, ast.Expr) else None
    return (_runpy_call(call) == "run_module" and bool(call.args) and isinstance(call.args[0], ast.Constant)
            and call.args[0].value == ENTRY_MODULE)


def runtime_prelude(runtime_json):
    """Compiled prelude of [interpreter, -I, -c, code ending in runpy.run_module('hermes_cli.main', ...)]."""
    try:
        argv = json.loads(runtime_json)
    except ValueError:
        raise SystemExit(UNREADABLE) from None
    if not (isinstance(argv, list) and all(isinstance(a, str) for a in argv) and "-c" in argv[1:]):
        raise SystemExit(UNREADABLE)
    flag_end = argv.index("-c", 1)
    if not argv[0] or len(argv) != flag_end + 2:  # interpreter, flags, -c, code and nothing after it
        raise SystemExit(UNREADABLE)
    try:
        tree = ast.parse(argv[-1], SOURCE)
    except (SyntaxError, ValueError):  # ValueError: NUL bytes in the code
        raise SystemExit(UNREADABLE) from None
    if not (tree.body and _is_hermes_entry(tree.body[-1])):
        raise SystemExit(UNREADABLE)
    prelude = ast.Module(body=tree.body[:-1], type_ignores=[])
    if any(_runpy_call(node) for node in ast.walk(prelude)):  # it would start a program before the target
        raise SystemExit(UNREADABLE)
    flags = argv[1:flag_end]
    if flags != ["-I"]:
        raise SystemExit(f"hermes-python.sh: unsupported runtime flags {flags}")
    try:
        return compile(prelude, SOURCE, "exec")
    except (SyntaxError, ValueError):  # parses, but does not compile (a top-level return)
        raise SystemExit(UNREADABLE) from None


def _payload_fd(payload):
    """An inheritable fd on an unlinked file holding *payload*; it survives exec, and nothing is left on disk."""
    fd, path = tempfile.mkstemp(prefix="hermes-runner.")
    os.unlink(path)
    os.write(fd, json.dumps(payload).encode())
    os.set_inheritable(fd, True)
    return fd


def _read_fd(fd):
    chunks = []
    while chunk := os.pread(fd, 1 << 20, sum(map(len, chunks))):
        chunks.append(chunk)
    return json.loads(b"".join(chunks))


def read_payload(argv):
    """(launch inputs, payload fd): unpacked from argv on a start, from the payload fd on a relaunch."""
    if argv[1:2] == ["--payload-fd"] and len(argv) == 3:
        fd = int(argv[2])
        return _read_fd(fd), fd
    args = argv[1:]
    first = ""
    if args[:1] == ["--first"]:
        first, args = args[1], args[2:]
    runtime_json, repo_root, *user_args = args
    extra = os.environ.get("HERMES_PYTHON_EXTRA_PATH", "")
    payload = {"runtime": runtime_json, "repo_root": repo_root, "args": user_args, "first": first,
               "extra": [p for p in extra.split(os.pathsep) if p]}
    return payload, _payload_fd(payload)


def run_target(args):
    if args[0] == "-m":
        sys.argv = ["-m", *args[2:]]
        runpy.run_module(args[1], run_name="__main__", alter_sys=True)
    else:
        sys.argv = list(args)
        runpy.run_path(args[0], run_name="__main__")


def main():
    if sys.argv[1:2] == ["--validate"] and len(sys.argv) == 3:
        runtime_prelude(sys.argv[2])
        return
    payload, fd = read_payload(sys.argv)
    prelude = runtime_prelude(payload["runtime"])
    sys.argv = [sys.argv[0], "--payload-fd", str(fd)]
    exec(prelude, {"__name__": "__hermes_runtime__"})
    # the bootstrap has run and will not relaunch any more: nothing below may reach the target's children
    os.close(fd)
    os.environ.pop("HERMES_PYTHON_EXTRA_PATH", None)
    if "hermes_bootstrap" not in sys.modules:
        raise SystemExit("hermes-python.sh: the Hermes runtime command did not load hermes_bootstrap")
    for path in (payload["repo_root"], *payload["extra"]):
        if path not in sys.path:
            sys.path.append(path)
    if payload["first"]:  # the verified pytest generation outranks the Hermes env and the repo
        sys.path[:] = [payload["first"], *(p for p in sys.path if p != payload["first"])]
    run_target(payload["args"])


if __name__ == "__main__":
    main()
